from pathlib import Path
import unittest


class SniperEntryFilterMigrationTests(unittest.TestCase):

    def test_live_entry_candidates_trigger_on_first_external_buy(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261217130000_sniper_enter_on_first_external_buy.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("ORDER BY t.event_at ASC, t.id ASC", migration)
        self.assertIn("t.side = 'buy'", migration)
        self.assertIn("t.sol_amount >= 0.005", migration)
        self.assertIn("first_buy.first_buy_received_at >= pg_catalog.now() - interval '40 seconds'", migration)
        self.assertNotIn("distinct_buyers", migration)
        self.assertNotIn("trade_count BETWEEN", migration)
        self.assertNotIn("buy_sol >= stats.sell_sol", migration)
        self.assertIn("SET min_buy_count = 1", migration)

    def test_paper_and_live_entry_gates_enforce_buy_count_and_socials(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233100_sniper_enforce_entry_social_and_buy_count.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("v_user.min_buy_count", migration)
        self.assertIn("s.min_buy_count", migration)
        self.assertIn("v_user.require_socials", migration)
        self.assertIn("s.require_socials", migration)
        self.assertIn("sniper.token_social_status", migration)
        self.assertIn("ss.has_socials is true", migration)

    def test_entry_filters_are_fail_closed_and_service_role_only(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233100_sniper_enforce_entry_social_and_buy_count.sql"
        ).read_text(encoding="utf-8")

        self.assertIn(") < greatest(1,v_user.min_buy_count) then continue; end if;", migration)
        self.assertIn(") >= greatest(1,s.min_buy_count)", migration)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_paper_engine_process(text)", migration)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_live_entry_candidates()", migration)
        self.assertIn("TO service_role", migration)

    def test_paper_entry_serializes_concurrent_user_mint_evaluations(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261202194500_sniper_serialize_paper_entry_per_mint.sql"
        ).read_text(encoding="utf-8")

        lock = "pg_catalog.pg_advisory_xact_lock("
        position_lookup = "select p.* into v_position from sniper.paper_positions p"
        self.assertIn(lock, migration)
        self.assertIn("pg_catalog.hashtextextended(v_user.telegram_id::text || ':' || p_mint, 0)", migration)
        self.assertLess(migration.index(lock), migration.index(position_lookup))
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_paper_engine_process(text)", migration)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_paper_engine_process(text) TO service_role", migration)


if __name__ == "__main__":
    unittest.main()
