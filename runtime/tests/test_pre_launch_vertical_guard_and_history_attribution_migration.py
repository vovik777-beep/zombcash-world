from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261228235900_pre_launch_vertical_guard_and_history_attribution.sql"
ENGINE = (ROOT / "sniper_live_engine.py").read_text(encoding="utf-8")


class PreLaunchVerticalGuardMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sql = MIGRATION.read_text(encoding="utf-8")

    def test_prelaunch_wrapper_uses_fresh_independent_buy_as_candidate_entry(self):
        self.assertIn("latest_independent_buy AS MATERIALIZED", self.sql)
        self.assertIn("t.side = 'buy'", self.sql)
        self.assertIn("t.signature IS NOT NULL", self.sql)
        self.assertIn("t.trader IS DISTINCT FROM", self.sql)
        self.assertIn("t.event_at BETWEEN pg_catalog.now() - interval '5 seconds'", self.sql)
        self.assertIn("t.received_at BETWEEN pg_catalog.now() - interval '5 seconds'", self.sql)
        self.assertIn("'_candidate_entry'", self.sql)
        self.assertIn("public.sniper_live_vertical_reversal_guard(", self.sql)

    def test_wrapper_is_service_role_only(self):
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_pre_launch_vertical_reversal_guard(text,jsonb)", self.sql)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_pre_launch_vertical_reversal_guard(text,jsonb)", self.sql)
        self.assertIn("TO service_role", self.sql)

    def test_position_history_copies_explicit_strategy_without_guessing(self):
        self.assertIn("NEW.history_entry_strategy := NULLIF(NEW.source_attribution ->> 'strategy', '')", self.sql)
        self.assertIn("WHERE p.history_entry_strategy IS NULL", self.sql)
        self.assertIn("NULLIF(p.source_attribution ->> 'strategy', '') IS NOT NULL", self.sql)

    def test_prelaunch_worker_fails_closed_when_guard_is_unavailable_or_defers(self):
        start = ENGINE.index("async def pre_launch_entry_worker")
        end = ENGINE.index("\ndef _effective_stop_loss_trigger_pct", start)
        worker = ENGINE[start:end]
        self.assertIn('"rpc/sniper_pre_launch_vertical_reversal_guard"', worker)
        self.assertIn('vertical_action != "allow"', worker)
        self.assertIn('vertical_action, vertical_reason = "defer_buy"', worker)
        self.assertIn('"preLaunchVerticalGuardDeferred"', worker)
        self.assertIn('_pre_launch_claim_diagnostic(', worker)
        self.assertIn('"guard_rejected"', worker)
        self.assertIn('action="complete"', worker)
        self.assertLess(worker.index('"rpc/sniper_pre_launch_vertical_reversal_guard"'), worker.index("await submit_live_order("))


if __name__ == "__main__":
    unittest.main()
