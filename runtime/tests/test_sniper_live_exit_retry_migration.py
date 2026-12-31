from pathlib import Path
import unittest


class SniperLiveExitRetryMigrationTests(unittest.TestCase):
    def test_retry_rpc_allows_only_confirmed_or_cooldown_expired_failed_orders(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233200_sniper_live_exit_retry_cooldown.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("public.sniper_live_exit_retry_allowed", migration)
        self.assertIn("v_status='failed'", migration)
        self.assertIn("v_status='confirmed'", migration)
        self.assertIn("v_updated_at <= pg_catalog.now()", migration)
        self.assertIn("Unknown and in-flight outcomes are never retried automatically", migration)

    def test_failed_exit_attempt_is_recorded_on_the_matching_open_position(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233200_sniper_live_exit_retry_cooldown.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("public.sniper_live_position_note_exit_attempt", migration)
        self.assertIn("p.status='open'", migration)
        self.assertIn("o.side='sell'", migration)
        self.assertIn("o.status='failed'", migration)
        self.assertIn("o.wallet_id=p.wallet_id", migration)
        self.assertIn("o.mint=p.mint", migration)

    def test_manual_retry_after_unsigned_6024_is_owner_scoped_and_never_automated(self):
        root = Path(__file__).resolve().parents[1]
        migration = (
            root / "supabase" / "migrations"
            / "20261216215000_sniper_live_manual_exit_retry_after_6024.sql"
        ).read_text(encoding="utf-8")
        engine = (root / "sniper_live_engine.py").read_text(encoding="utf-8")

        self.assertIn("public.sniper_live_manual_exit_retry_allowed", migration)
        self.assertIn("p.telegram_id = p_telegram_id", migration)
        self.assertIn("p.status = 'open'", migration)
        self.assertIn("o.status = 'failed'", migration)
        self.assertIn("o.signature IS NULL", migration)
        self.assertIn("o.error_code = 'pump_program_overflow_6024_after_fresh_quote'", migration)
        self.assertIn("w.custody_mode = 'managed'", migration)
        self.assertIn("pending.status IN ('prepared','broadcasting','submitted','unknown')", migration)
        self.assertIn("rpc/sniper_live_manual_exit_retry_allowed", engine)
        self.assertIn("allow_manual_exit=True", engine)

    def test_automatic_sell_retry_uses_short_bounded_cooldown_without_relaxing_chain_guards(self):
        engine = (Path(__file__).resolve().parents[1] / "sniper_live_engine.py").read_text(encoding="utf-8")
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233200_sniper_live_exit_retry_cooldown.sql"
        ).read_text(encoding="utf-8")

        self.assertIn('"p_cooldown_seconds": 30', engine)
        self.assertNotIn('"p_cooldown_seconds": 300', engine)
        self.assertIn("v_status = 'unknown'", migration)
        self.assertIn("interval '180 seconds'", migration)
        self.assertIn("_signed_sell_chain_status_allows_retry", engine)
        self.assertIn("_positive_live_sell_balance", engine)

    def test_live_health_requires_retry_support_before_arming(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase"
            / "migrations"
            / "20261128233200_sniper_live_exit_retry_cooldown.sql"
        ).read_text(encoding="utf-8")
        api = (Path(__file__).resolve().parents[1] / "api_server.py").read_text(encoding="utf-8")

        self.assertIn("as exit_retry", migration)
        self.assertIn("as exit_attempt_recording", migration)
        self.assertIn("as entry_buy_count_filter", migration)
        self.assertIn("as entry_social_filter", migration)
        self.assertIn("and exit_retry and exit_attempt_recording and entry_buy_count_filter and entry_social_filter", migration)
        self.assertIn('checks.get("entry_buy_count_filter") is True', api)
        self.assertIn('checks.get("entry_social_filter") is True', api)
        self.assertIn('checks.get("exit_retry") is True', api)
        self.assertIn('checks.get("exit_attempt_recording") is True', api)


if __name__ == "__main__":
    unittest.main()
