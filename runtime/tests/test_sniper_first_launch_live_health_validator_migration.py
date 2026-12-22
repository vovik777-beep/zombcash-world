from pathlib import Path
import unittest


class FirstLaunchLiveHealthValidatorMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261223100000_first_launch_live_health_validator.sql").read_text(encoding="utf-8").lower()

    def test_first_launch_is_valid_without_market_buy_count_filters(self):
        self.assertIn("f.buys_m5') = 0", self.migration)
        self.assertIn("f.sells_m5') = 0", self.migration)
        self.assertIn("s.min_buy_count') = 0", self.migration)
        self.assertIn("sniper.legacy_live_entry_candidates_before_first_buy()", self.migration)
        self.assertIn("count(distinct t.trader)", self.migration)
        self.assertIn("s.min_buy_count') > 0", self.migration)

    def test_first_launch_is_valid_without_social_filter_but_legacy_keeps_it(self):
        self.assertIn("v_first_buy_source, ''), 'require_socials') = 0", self.migration)
        self.assertIn("v_first_buy_source, ''), 'token_social_status') = 0", self.migration)
        self.assertIn("not s.require_socials or exists", self.migration)
        self.assertIn("ss.has_socials is true", self.migration)


if __name__ == "__main__":
    unittest.main()
