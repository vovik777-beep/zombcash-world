from datetime import datetime, timezone
from pathlib import Path
import unittest
import time
from unittest.mock import patch

from sniper_live_engine import (
    _candidate_profitability_priority,
    _candidate_request_priority,
    _candidate_priority_sort_key,
    _select_live_entry_candidates,
    _source_profitability_priority,
)


NOW = datetime(2026, 12, 25, 19, 0, tzinfo=timezone.utc)


class LiveCandidateProfitabilityPriorityTests(unittest.TestCase):
    def setUp(self):
        # Synthetic fixtures, not hard-coded production statistics.
        self.snapshot = {"route_scores": {"first_launch": [-10, 50], "jupiter": [-2, 50], "boost_listing": [-3, 100]},
                         "source_scores": {"dex_latest_ads": [7, 30], "geckoterminal_new_pools": [-6, 100], "gmgn_cto": [-2, 50], "gmgn_featured_signal": [-4, 50]},
                         "pair_scores": {"launch:shrine|trade:shrine": [-4, 100], "launch:pumpdev|trade:shrine": [-10, 100], "launch:pumpportal|trade:shrine": [-20, 30]}}
        cache = patch.dict("sniper_live_engine._LIVE_PROFITABILITY_CACHE", {0: (time.monotonic()+60, self.snapshot)}, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

    def test_positive_attributed_source_ranks_above_large_negative_source(self):
        positive = {
            "execution_route": "boost_listing",
            "_candidate_feed": "sniper_live_entry_candidates_mux_v2",
            "source_keys": ["dex_latest_ads"],
            "entry_at": NOW.isoformat(),
        }
        negative = {
            "execution_route": "boost_listing",
            "_candidate_feed": "sniper_live_entry_candidates_mux_v2",
            "source_keys": ["geckoterminal_new_pools"],
            "entry_at": NOW.isoformat(),
        }
        self.assertGreater(
            _candidate_profitability_priority(positive, NOW),
            _candidate_profitability_priority(negative, NOW),
        )

    def test_first_launch_pair_uses_observed_pair_profitability(self):
        shrine = {
            "_candidate_feed": "sniper_first_launch_event_candidates",
            "execution_route": "pump",
            "source_keys": ["launch:shrine", "trade:shrine"],
            "entry_at": NOW.isoformat(),
        }
        pumpdev = {
            "_candidate_feed": "sniper_first_launch_event_candidates",
            "execution_route": "pump",
            "source_keys": ["launch:pumpdev", "trade:shrine"],
            "entry_at": NOW.isoformat(),
        }
        pumpportal = {
            "_candidate_feed": "sniper_first_launch_event_candidates",
            "execution_route": "pump",
            "source_keys": ["launch:pumpportal", "trade:shrine"],
            "entry_at": NOW.isoformat(),
        }
        self.assertGreater(_source_profitability_priority(shrine), _source_profitability_priority(pumpdev))
        self.assertGreater(_source_profitability_priority(pumpdev), _source_profitability_priority(pumpportal))

    def test_exact_gecko_cto_pair_uses_profitability_rank_without_override(self):
        exact = {
            "execution_route": "jupiter",
            "source_keys": ["geckoterminal_new_pools", "gmgn_cto"],
            "source_details": {"discovery_source_keys": ["gmgn_cto"]},
            "entry_at": NOW.isoformat(),
        }
        # The exact matcher requires the discovery key and GeckoTerminal launch key.
        exact["source_details"]["discovery_source_keys"] = ["gmgn_cto"]
        exact["source_details"]["launch_source"] = "geckoterminal_new_pools"
        gecko_only = {
            "execution_route": "jupiter",
            "source_keys": ["geckoterminal_new_pools"],
            "source_details": {"discovery_source_keys": []},
            "entry_at": NOW.isoformat(),
        }
        cto_only = {
            "execution_route": "jupiter",
            "source_keys": ["gmgn_cto"],
            "source_details": {"discovery_source_keys": ["gmgn_cto"]},
            "entry_at": NOW.isoformat(),
        }
        with patch.dict("os.environ", {}, clear=True):
            self.assertNotEqual(_candidate_request_priority(exact, NOW), "buy_top")
            self.assertNotEqual(_candidate_request_priority(gecko_only, NOW), "buy_top")
            self.assertNotEqual(_candidate_request_priority(cto_only, NOW), "buy_top")
            self.assertFalse(_candidate_priority_sort_key(exact, NOW)[0])
        with patch.dict("os.environ", {"SNIPER_ENABLE_LEGACY_GECKO_GMGN_DOUBLE_LOT": "1"}, clear=True):
            self.assertEqual(_candidate_request_priority(exact, NOW), "buy_top")
            self.assertTrue(_candidate_priority_sort_key(exact, NOW)[0])

    def test_underperforming_pump_candidate_is_demoted_below_regular_buy(self):
        weak = {
            "_candidate_feed": "sniper_first_launch_event_candidates",
            "execution_route": "pump",
            "source_keys": ["launch:pumpdev", "trade:shrine"],
            "entry_at": NOW.isoformat(),
        }
        stronger = {
            "_candidate_feed": "sniper_live_entry_candidates_mux_v2",
            "execution_route": "jupiter",
            "source_keys": ["gmgn_cto"],
            "entry_at": NOW.isoformat(),
        }
        self.assertEqual(_candidate_request_priority(weak, NOW), "buy_low")
        self.assertEqual(_candidate_request_priority(stronger, NOW), "buy")

    def test_duplicate_gmgn_event_tags_collapse_to_one_family(self):
        one = {"source_keys": ["gmgn_signal"]}
        many = {"source_keys": ["gmgn_signal", "gmgn_dev_burn", "gmgn_volume_burst", "telegram:gmgn"]}
        self.assertEqual(_source_profitability_priority(one), _source_profitability_priority(many))

    def test_expired_scores_do_not_use_static_historical_baseline(self):
        row = {"source_keys": ["dex_latest_ads"]}
        with patch.dict("sniper_live_engine._LIVE_PROFITABILITY_CACHE", {0: (time.monotonic()-1, self.snapshot)}, clear=True):
            self.assertEqual(_source_profitability_priority(row), 0.0)

    def test_batch_is_profitability_sorted_before_limit(self):
        profitable = {
            "execution_route": "boost_listing",
            "source_keys": ["dex_latest_ads"],
            "entry_at": NOW.isoformat(),
        }
        weak = {
            "execution_route": "boost_listing",
            "source_keys": ["geckoterminal_new_pools"],
            "entry_at": NOW.isoformat(),
        }
        selected = _select_live_entry_candidates([weak, profitable], limit=1)
        self.assertEqual(selected, [profitable])


class LiveCandidateProfitabilityMigrationTests(unittest.TestCase):
    def test_mux_interleaves_routes_and_returns_candidates_for_runtime_ranking(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261225191000_live_candidate_profitability_queue.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("ORDER BY m.route_priority DESC,", migration)
        self.assertIn("pg_catalog.substr", migration)
        self.assertNotIn("substring(", migration)
        self.assertIn("ORDER BY m.ordinality,m.entry_at DESC,m.mint", migration)
        self.assertIn("LIMIT 100;", migration)
        self.assertIn("refusing unsafe rewrite", migration)
        self.assertIn("Expected final MUX LIMIT 100 fragment was not found", migration)


if __name__ == "__main__":
    unittest.main()
