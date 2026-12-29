"""Behavioral regression tests for the profitability/execution safeguards."""
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
import time

import sniper_live_engine as engine


class AdaptiveExposureTests(TestCase):
    def test_only_materially_negative_large_cohort_is_limited(self):
        row = {"telegram_id": 5, "_candidate_feed": "sniper_first_launch_event_candidates",
               "execution_route": "pump", "source_keys": ["launch:shrine", "trade:shrine"]}
        scores = {"route_scores": {"first_launch": [-15.6, 134]}, "source_scores": {}, "pair_scores": {}}
        with patch.dict(engine._LIVE_PROFITABILITY_CACHE, {5: (time.monotonic()+60, scores)}, clear=True):
            self.assertEqual(engine._entry_risk_budget(row)["max_parallel"], 2)
            self.assertEqual(engine._entry_risk_budget(row)["lane"], "first_launch")
            scores["route_scores"]["first_launch"] = [-15.6, 12]
            self.assertIsNone(engine._entry_risk_budget(row))
            scores["route_scores"]["first_launch"] = [2, 134]
            self.assertIsNone(engine._entry_risk_budget(row))

    def test_prelaunch_isolated_from_dex_and_expiry_fails_neutral(self):
        scores = {"route_scores": {"prelaunch": [-13.8, 312], "jupiter": [1, 50]}}
        row = {"telegram_id": 5, "candidate_feed": "sniper_pre_launch_ready_targets", "strategy": "pre_launch_entry"}
        with patch.dict(engine._LIVE_PROFITABILITY_CACHE, {5: (time.monotonic()+60, scores)}, clear=True):
            self.assertEqual(engine._entry_risk_budget(row)["lane"], "prelaunch")
            self.assertIsNone(engine._entry_risk_budget({"telegram_id": 5, "execution_route": "jupiter"}))
            engine._LIVE_PROFITABILITY_CACHE[5] = (time.monotonic()-1, scores)
            self.assertIsNone(engine._entry_risk_budget(row))

    def test_explicit_rollback_guard(self):
        row = {"telegram_id": 5, "execution_route": "jupiter"}
        with patch.dict(engine._LIVE_PROFITABILITY_CACHE, {5: (time.monotonic()+60, {"route_scores": {"jupiter": [-30, 100]}})}, clear=True), patch.dict("os.environ", {"SNIPER_PROFITABILITY_EXPOSURE_GUARD":"false"}):
            self.assertIsNone(engine._entry_risk_budget(row))


class EvidenceBasedExitTests(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.row = {"execution_route":"jupiter", "opened_at": (self.now-timedelta(seconds=31)).isoformat(),
                    "last_mark_at":self.now.isoformat(), "net_pnl_pct":-3, "peak_net_pnl_pct":1}
        self.flow = {"sell_count":3,"buy_count":0,"buy_sol":0,"sell_sol":0.2,
                     "first_price_sol":1,"last_price_sol":0.95,"unique_buyers":0}

    def test_negative_early_flow_can_exit_dex_and_pump(self):
        for route in ["pump","jupiter","boost_listing"]:
            self.assertTrue(engine._early_weak_flow_exit(dict(self.row, execution_route=route), self.now, self.flow))

    def test_no_timer_only_sell_and_no_tape_before_entry(self):
        self.assertFalse(engine._early_weak_flow_exit(self.row, self.now, None))
        self.assertFalse(engine._early_weak_flow_exit(dict(self.row, opened_at=(self.now-timedelta(seconds=29)).isoformat()), self.now, self.flow))
        self.assertFalse(engine._early_weak_flow_exit(dict(self.row, peak_net_pnl_pct=6), self.now, self.flow))
        self.assertFalse(engine._early_weak_flow_exit(dict(self.row, last_mark_at=(self.now-timedelta(seconds=11)).isoformat()), self.now, self.flow))
        self.assertFalse(engine._early_weak_flow_exit(self.row, self.now, dict(self.flow,last_price_sol=1.01)))

    def test_jupiter_locks_retraced_profit_without_changing_take_or_stop(self):
        row = {"execution_route":"jupiter","net_pnl_pct":4,"peak_net_pnl_pct":16,
               "take_profit_pct":12,"stop_loss_pct":70,"max_slippage_bps":300}
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(engine._live_price_exit_reason(row, stage=0, staged=True),"profit_lock")
            self.assertEqual(engine._live_price_exit_reason(dict(row,net_pnl_pct=12),stage=0,staged=True),"take_profit")
            self.assertEqual(engine._live_price_exit_reason(dict(row,net_pnl_pct=-70),stage=0,staged=True),"stop")
            self.assertIsNone(engine._live_price_exit_reason(dict(row,net_pnl_pct=6,peak_net_pnl_pct=9),stage=0,staged=True))


class SellRouteFallbackTests(TestCase):
    def test_terminal_failure_reorders_but_does_not_disable_route(self):
        routes=[("jupiter",5),("auto",8),("shrine",12)]
        with patch.dict(engine._LIVE_SELL_ROUTE_FAILURES, {}, clear=True):
            engine._remember_live_sell_route_failure(5,"mint","jupiter",{"status":"unknown","orderId":"x","errorCode":"confirmed_sell_chain_failure"})
            self.assertEqual(engine._prefer_unfailed_sell_routes(routes,5,"mint"),routes)
            engine._remember_live_sell_route_failure(5,"mint","jupiter",{"status":"failed","orderId":"x","errorCode":"confirmed_sell_chain_failure"})
            self.assertEqual(engine._prefer_unfailed_sell_routes(routes,5,"mint"),[routes[1],routes[2],routes[0]])
            self.assertEqual(engine._prefer_unfailed_sell_routes(routes,6,"mint"),routes)
            self.assertEqual(engine._prefer_unfailed_sell_routes(routes,5,"different"),routes)
