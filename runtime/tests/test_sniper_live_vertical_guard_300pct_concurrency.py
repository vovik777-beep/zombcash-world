from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261224190000_vertical_guard_300pct_threshold.sql"
ENGINE = ROOT / "sniper_live_engine.py"


class VerticalGuard300PctAndConcurrencyTests(unittest.TestCase):
    def test_source_spike_threshold_is_300_percent(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("price_change_5m_pct >= 300", sql)
        self.assertNotIn("price_change_5m_pct >= 100", sql)

    def test_tape_arm_threshold_is_four_x(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("s.peak_price>=s.first_price*4.0", sql)
        self.assertNotIn("s.peak_price>=s.first_price*2.0", sql)

    def test_vertical_guard_collapses_identical_concurrent_checks(self):
        engine = ENGINE.read_text(encoding="utf-8")
        self.assertIn("_VERTICAL_GUARD_INFLIGHT", engine)
        self.assertIn("_VERTICAL_GUARD_CACHE_TTL_SECONDS = 1.25", engine)
        self.assertIn("json.dumps(details, sort_keys=True", engine)

    def test_first_launch_does_not_double_acquire_buy_priority_lease(self):
        engine = ENGINE.read_text(encoding="utf-8")
        self.assertIn("_priority_already_acquired=True", engine)
        self.assertIn("priority_already_acquired = bool(kwargs.pop", engine)
        self.assertIn("_priority_already_acquired=True", engine)
        self.assertIn("priority_already_acquired = bool(kwargs.pop", engine)


if __name__ == "__main__":
    unittest.main()
