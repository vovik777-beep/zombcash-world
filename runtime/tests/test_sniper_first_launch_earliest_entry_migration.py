from pathlib import Path
import unittest


class FirstLaunchEarliestEntryMigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        self.migration = (root / "supabase" / "migrations" /
            "20261223090000_first_launch_earliest_first_buy.sql").read_text(encoding="utf-8").lower()

    def test_first_buy_is_eligible_without_market_enrichment(self):
        self.assertIn("f.event_at,", self.migration)
        self.assertIn("f.price_sol,", self.migration)
        self.assertNotIn("aggregator_at", self.migration)
        self.assertNotIn("liquidity_usd", self.migration)
        self.assertNotIn("volume_m5_usd", self.migration)
        self.assertNotIn("market_cap_usd", self.migration)
        self.assertNotIn("buys_m5", self.migration)
        self.assertNotIn("sells_m5", self.migration)

    def test_mayhem_is_the_only_token_quality_exclusion(self):
        self.assertIn("and l.is_mayhem is not true", self.migration)
        self.assertNotIn("require_socials", self.migration)
        self.assertNotIn("creator_policy", self.migration)
        self.assertNotIn("f.sol_amount", self.migration)

    def test_earliest_first_buy_is_selected_first(self):
        self.assertIn("order by f.event_at asc, f.received_at asc, f.mint asc", self.migration)

    def test_account_and_execution_safety_gates_are_preserved(self):
        for fragment in (
            "s.enabled is true",
            "s.live_armed is true",
            "s.live_confirmed_at is not null",
            "w.status='active'",
            "w.custody_mode='managed'",
            "w.vault_secret_id is not null",
            "not exists (",
            "s.max_open_positions",
            "f.event_at between now()-interval '15 seconds' and now()",
        ):
            self.assertIn(fragment, self.migration)


if __name__ == "__main__":
    unittest.main()
