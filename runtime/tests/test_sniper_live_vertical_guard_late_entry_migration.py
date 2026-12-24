from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
GUARD_MIGRATION = ROOT / "supabase" / "migrations" / "20261224200000_vertical_guard_first_buy_baseline_and_gmgn_1h.sql"
FIRST_LAUNCH_MIGRATION = ROOT / "supabase" / "migrations" / "20261224201000_first_launch_largest_buy_share_70.sql"


class VerticalGuardLateEntryMigrationTests(unittest.TestCase):
    def test_source_metrics_include_gmgn_one_hour_runup(self):
        sql = GUARD_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("price_change_5m_pct >= 300", sql)
        self.assertIn("price_change_1h_pct >= 300", sql)
        self.assertIn("interval '30 minutes'", sql)
        self.assertIn("recent_source_reported_300pct_plus_5m_or_1h_runup", sql)
        self.assertIn("UPDATE public.sniper_gmgn_signal_events", sql)
        self.assertIn("UPDATE public.sniper_discovery_candidates", sql)
        self.assertIn("regexp_match", sql)
        self.assertIn("k.value->>'event_id'=e.id::text", sql)
        self.assertIn("d.last_seen_at>=pg_catalog.now()-interval '3 hours'", sql)
        self.assertIn("jsonb_typeof(d.source_details)='object'", sql)

    def test_entry_is_compared_to_first_independent_buy_baseline(self):
        sql = GUARD_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("sniper.first_launch_buys", sql)
        self.assertIn("sniper.token_trades", sql)
        self.assertIn("f.signature IS NOT NULL", sql)
        self.assertIn("t.signature IS NOT NULL", sql)
        self.assertIn("f.trader<>f.creator", sql)
        self.assertIn("t.trader<>lc.creator", sql)
        self.assertIn("interval '3 hours'", sql)
        self.assertIn("interval '180 seconds'", sql)
        self.assertIn("c.price_sol>=f.price_sol*4.0", sql)
        self.assertIn("candidate_entry_input", sql)
        self.assertIn("t.signature IS NOT NULL AND t.price_sol>0", sql)
        self.assertIn("i.event_at-interval '180 seconds'", sql)
        self.assertIn("Boost/Listing candidates may not carry an execution price", sql)
        self.assertIn("entry_price_4x_from_first_independent_buy", sql)
        self.assertIn("candidate_entry.event_at IS NOT NULL AS has_candidate", sql)
        self.assertIn("decision.has_candidate", sql)
        self.assertIn("decision.has_open AND decision.tape_triggered THEN 'emergency_exit'", sql)

    def test_existing_tape_exit_protection_and_zombcash_bypass_remain(self):
        sql = GUARD_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("s.peak_price>=s.first_price*4.0", sql)
        self.assertIn("r.down_ticks>=3", sql)
        self.assertIn("decision.has_open AND decision.tape_triggered THEN 'emergency_exit'", sql)
        self.assertIn("6cCBF9gtyp3c6VmyxUWzETk3yFmxhjvPm15cxicfpump", sql)

    def test_first_launch_threshold_migration_changes_only_50_to_70_predicate(self):
        sql = FIRST_LAUNCH_MIGRATION.read_text(encoding="utf-8")
        self.assertIn("AND concentration.max_buy_share <= 0.50", sql)
        self.assertIn("AND concentration.max_buy_share <= 0.70", sql)
        self.assertIn("pg_catalog.strpos", sql)
        self.assertIn("refusing unrelated function replacement", sql)


if __name__ == "__main__":
    unittest.main()
