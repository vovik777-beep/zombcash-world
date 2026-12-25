from pathlib import Path
import unittest


class ExactGeckoGmgnCtoDoubleLotMigrationTests(unittest.TestCase):
    def test_double_lot_requires_both_exact_source_keys_and_exactly_two_x(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261225194000_exact_gecko_gmgn_cto_double_lot_authorization.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("ARRAY['geckoterminal_new_pools','gmgn_cto']::text[]", migration)
        self.assertIn("p_amount = c.max_trade_sol * 2", migration)
        self.assertIn("p_amount IS DISTINCT FROM v_base_amount * 2", migration)
        self.assertIn("app.sniper_gecko_gmgn_cto_double_lot_authorized", migration)
        self.assertIn("p_amount > v_settings.max_trade_sol * 2", migration)
        self.assertIn("live_order_exceeds_max_trade", migration)

    def test_both_boost_and_dex_order_prepare_paths_validate_the_pair(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261225194000_exact_gecko_gmgn_cto_double_lot_authorization.sql"
        ).read_text(encoding="utf-8")
        self.assertGreaterEqual(
            migration.count("sniper_live_exact_gecko_gmgn_cto_double_lot_allowed("),
            4,
        )
        self.assertIn("boost_listing_amount_mismatch", migration)
        self.assertIn("dex_entry_not_authorized", migration)


if __name__ == "__main__":
    unittest.main()
