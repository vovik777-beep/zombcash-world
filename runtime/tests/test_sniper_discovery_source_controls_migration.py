from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261222185000_sniper_live_discovery_source_controls.sql"
).read_text(encoding="utf-8")


class DiscoverySourceControlsMigrationTests(unittest.TestCase):
    def test_persists_discovery_source_settings_on_existing_admin_singleton(self):
        self.assertIn("alter table public.sniper_smart_money_source_settings", MIGRATION)
        self.assertIn("add column if not exists discovery_sources jsonb not null default", MIGRATION)

    def test_default_configuration_contains_all_four_independent_branches(self):
        for branch in ("new_launches", "dex_selection", "boost_listing", "telegram_social"):
            self.assertIn(f'"{branch}"', MIGRATION)

    def test_default_configuration_keeps_existing_sources_enabled(self):
        self.assertGreaterEqual(MIGRATION.count(":true"), 10)
        self.assertIn('"pumpdev":true', MIGRATION)
        self.assertIn('"pumpportal_launches":true', MIGRATION)
        self.assertIn('"gmgn_telegram":true', MIGRATION)
        self.assertIn('"geckoterminal_new_pools":true', MIGRATION)


if __name__ == "__main__":
    unittest.main()
