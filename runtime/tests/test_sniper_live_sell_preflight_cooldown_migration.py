from pathlib import Path
import unittest


class SniperLiveSellPreflightCooldownMigrationTests(unittest.TestCase):
    def test_terminal_sell_failures_respect_requested_cooldown(self):
        migration = Path(__file__).parents[1] / "supabase" / "migrations" / "20261216223500_sniper_live_sell_preflight_cooldown.sql"
        sql = migration.read_text(encoding="utf-8")
        self.assertIn("p_cooldown_seconds integer DEFAULT 30", sql)
        self.assertIn("v_cooldown_seconds integer := greatest(1, least(coalesce(p_cooldown_seconds, 30), 900))", sql)
        self.assertIn("pg_catalog.make_interval(secs => v_cooldown_seconds)", sql)
        self.assertIn("pump_program_overflow_6024_after_fresh_quote", sql)
        self.assertIn("RETURN v_created_at <= pg_catalog.now()", sql)
        self.assertIn("pg_catalog.make_interval(secs => v_cooldown_seconds)", sql)


if __name__ == "__main__":
    unittest.main()
