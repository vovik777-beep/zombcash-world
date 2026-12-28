"""Regression checks for the guarded SQL migrations (production smoke runs in SQL)."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
MUX_NAME = "20261229023000_sniper_mux_capacity_snapshot.sql"
RET_NAME = "20261229023100_sniper_bounded_discovery_prelaunch_retention.sql"
MUX = (ROOT / "supabase/migrations" / MUX_NAME).read_text(encoding="utf-8")
RET = (ROOT / "supabase/migrations" / RET_NAME).read_text(encoding="utf-8")


class MuxCapacityAndRetentionTests(unittest.TestCase):
    def test_migrations_are_identical_in_both_deployment_paths(self):
        for name, expected in ((MUX_NAME, MUX), (RET_NAME, RET)):
            self.assertEqual((ROOT / "runtime/supabase/migrations" / name).read_text(encoding="utf-8"), expected)

    def test_mux_uses_private_snapshot_and_preserves_standalone_checks(self):
        self.assertEqual(MUX.count("COMMIT;"), 1)
        self.assertEqual(MUX.count("DO $smoke$"), 1)
        self.assertIn("capacity AS MATERIALIZED", MUX)
        self.assertIn("sniper.live_effective_open_limit", MUX)
        self.assertIn("e.effective_users IS NOT DISTINCT FROM a.effective_users", MUX)
        self.assertIn("AND o.status='confirmed' AND NOT EXISTS", MUX)
        self.assertIn("sniper.live_order_fills", MUX)
        self.assertIn("WHEN p_capacity_users IS NULL", MUX)
        for lane in ("dex", "pump", "boost"):
            users = "v_effective_users" if lane == "dex" else "v_capacity_users"
            self.assertIn(f"FROM sniper.mux_{lane}_candidates({users})", MUX)
            self.assertIn(f"sniper.mux_{lane}_candidates(bigint[])", MUX)
        self.assertIn("NULL::bigint[]", MUX)
        self.assertIn("mux_capacity_not_equivalent", MUX)
        self.assertIn("mux_lane_anchor_mismatch", MUX)
        self.assertIn("mux_empty_capacity_returned_candidates", MUX)
        self.assertIn("mux_pump_wrapper_policy_changed", MUX)
        self.assertIn("REVOKE ALL ON FUNCTION sniper.mux_capacity_snapshot()", MUX)
        self.assertNotRegex(MUX, r"(?i)\b(?:DELETE FROM|TRUNCATE|INSERT INTO|UPDATE)\s+sniper\.(?:live_orders|positions|live_order_fills|wallet_transactions)\b")

    def test_retention_is_bounded_and_does_not_delete_financial_records(self):
        self.assertEqual(RET.count("interval '24 hours'"), 2)
        self.assertIn("received_at < v_now-interval '6 hours'", RET)
        self.assertIn("received_at < v_now-interval '15 seconds'", RET)
        self.assertGreaterEqual(RET.count("FOR UPDATE SKIP LOCKED"), 6)
        self.assertIn("sniper_discovery_candidates_prune(1000)", RET)
        self.assertIn("sniper_gmgn_events_prune(1000)", RET)
        self.assertIn("sniper_pre_launch_create_events_prune(500)", RET)
        deleted = set(re.findall(r"(?i)\bDELETE FROM\s+([a-z_]+\.[a-z_]+)", RET))
        self.assertEqual(deleted, {
            "public.sniper_discovery_candidates", "public.sniper_gmgn_signal_events",
            "sniper.pre_launch_create_events", "sniper.live_position_price_marks", "sniper.first_launch_buys",
        })
        self.assertIn("unexpected_retention_foreign_key", RET)
        self.assertIn("pre_launch_claim_cascade_missing", RET)

    def test_single_prelaunch_cleanup_and_existing_marks_policy(self):
        self.assertIn("cron.alter_job(v_id,active=>false)", RET)
        self.assertIn("pre_launch_retention_job_not_unique", RET)
        self.assertIn("schedule=>'* * * * *',active=>true", RET)
        self.assertIn("interval '2 minutes'", RET)
        self.assertIn("interval '3 hours'", RET)
        # The generic ephemeral job must no longer compete for CREATE or claims.
        ephemeral = RET.split("CREATE OR REPLACE FUNCTION public.sniper_runtime_ephemeral_prune", 1)[1].split("DO $retention_cron$", 1)[0]
        self.assertNotIn("DELETE FROM sniper.pre_launch_create_events", ephemeral)
        self.assertNotIn("DELETE FROM sniper.pre_launch_create_claims", ephemeral)


if __name__ == "__main__":
    unittest.main()
