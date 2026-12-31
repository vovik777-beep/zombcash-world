from pathlib import Path
import unittest


class VerifiedExitParkingMigrationTests(unittest.TestCase):
    def test_parking_requires_verified_quantity_timer_and_no_unresolved_sell(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase" / "migrations"
            / "20261231140000_sniper_park_only_after_verified_balance_and_routes.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("p.quantity = p_verified_quantity", migration)
        self.assertIn("p.exit_unavailable_since IS NOT NULL", migration)
        self.assertIn("p_min_age_seconds < 300", migration)
        self.assertIn("o.status IN ('prepared', 'broadcasting', 'submitted', 'unknown')", migration)
        self.assertIn("sniper.live_order_fills", migration)
        self.assertIn("GRANT EXECUTE", migration)
        self.assertIn("TO service_role", migration)

    def test_live_engine_requires_exact_wallet_balance_and_conclusive_route_probes(self):
        engine = (
            Path(__file__).resolve().parents[1] / "sniper_live_engine.py"
        ).read_text(encoding="utf-8")
        self.assertIn("async def _verified_live_park_preflight", engine)
        self.assertIn("wallet_balance_missing_or_mismatched", engine)
        self.assertIn("wallet_balance_changed_after_route_probe", engine)
        self.assertIn("require_conclusive_routes=True", engine)
        self.assertIn("parking_probe=True", engine)
        self.assertIn("rpc/sniper_live_position_park_after_verified_exit_failure", engine)
        self.assertIn("conclusively_checked_routes", engine)
        self.assertIn("Provider errors/cooldowns never prove illiquidity", engine)


if __name__ == "__main__":
    unittest.main()
