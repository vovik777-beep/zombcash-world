from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261221151000_sniper_live_source_aware_candidate_mux.sql"
).read_text(encoding="utf-8")


class LiveSourceAwareCandidateMuxMigrationTests(unittest.TestCase):
    def test_preserves_deployed_production_route_priority(self):
        self.assertIn("3 AS route_priority", MIGRATION)
        self.assertIn("2 AS route_priority", MIGRATION)
        self.assertIn("1 AS route_priority", MIGRATION)
        self.assertIn("ORDER BY m.route_priority DESC,m.ordinality,m.mint", MIGRATION)
        self.assertIn("Match the deployed Production mux exactly: Boost/Listing first", MIGRATION)

    def test_boost_wins_overlap_then_dex_then_pump(self):
        self.assertIn("'boost_listing'::text AS execution_route", MIGRATION)
        self.assertIn("'jupiter'::text AS execution_route", MIGRATION)
        self.assertIn("'pump'::text AS execution_route", MIGRATION)
        self.assertGreater(
            MIGRATION.index("FROM boost_listing b"),
            MIGRATION.index("merged AS ("),
        )
        self.assertIn(
            "WHERE NOT EXISTS (\n    SELECT 1 FROM boost_listing b\n    WHERE b.telegram_id=d.telegram_id AND b.mint=d.mint",
            MIGRATION,
        )
        self.assertIn(
            "SELECT 1 FROM boost_listing b\n    WHERE b.telegram_id=p.telegram_id AND b.mint=p.mint",
            MIGRATION,
        )
        self.assertIn(
            "SELECT 1 FROM dex d\n      WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint",
            MIGRATION,
        )

    def test_source_attribution_keeps_discovery_and_chain_provenance(self):
        self.assertIn("dc.source_keys", MIGRATION)
        self.assertIn("dc.source_details", MIGRATION)
        self.assertIn("'trade:' || t.source", MIGRATION)
        self.assertIn("'launch:' || l.source", MIGRATION)
        self.assertIn("legacy_unattributed", MIGRATION)
        self.assertIn("m.entry_at", MIGRATION)

    def test_smart_money_is_not_added_to_primary_mux(self):
        self.assertNotIn("sniper_live_smart_money_entry_candidates", MIGRATION)
        self.assertNotIn("'smart_money'::text", MIGRATION)


if __name__ == "__main__":
    unittest.main()
