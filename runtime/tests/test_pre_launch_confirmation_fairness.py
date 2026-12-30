import pathlib
import unittest


ROOT = pathlib.Path(__file__).parents[2]


class PreLaunchConfirmationFairnessTests(unittest.TestCase):
    def test_inconclusive_events_are_deferred_without_extending_freshness(self):
        migration = ROOT / "supabase" / "migrations" / "20261229160000_pre_launch_confirmation_fairness.sql"
        sql = migration.read_text(encoding="utf-8").lower()
        self.assertIn("add column if not exists confirmation_retry_after", sql)
        self.assertIn("e.received_at >= clock_timestamp() - interval '30 seconds'", sql)
        self.assertIn("e.confirmation_retry_after <= clock_timestamp()", sql)
        self.assertIn("order by e.received_at desc, e.id desc", sql)
        self.assertIn("p_retry_seconds < 0.5 or p_retry_seconds > 3.0", sql)
        self.assertIn("confirmation_retry_after = null", sql)
        self.assertIn("to service_role", sql)
        self.assertIn("revoke all on function public.sniper_pre_launch_create_defer_batch", sql)

    def test_create_confirmation_rpc_uses_buy_top_priority(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn("from supabase_priority import priority_context", source)
        for marker in (
            '"rpc/sniper_pre_launch_create_pending_with_attribution"',
            '"rpc/sniper_pre_launch_create_confirm"',
            '"rpc/sniper_pre_launch_create_defer_batch"',
        ):
            position = source.index(marker)
            context_position = source.rfind('async with priority_context("buy_top")', 0, position)
            self.assertGreater(context_position, 0, marker)
            self.assertLess(position - context_position, 500, marker)

    def test_worker_batches_inconclusive_rows_for_short_cooldown(self):
        source = (ROOT / "runtime" / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn('rpc/sniper_pre_launch_create_defer_batch', source)
        self.assertIn('"p_retry_seconds": 1.5', source)
        self.assertIn("deferred_rows.append", source)
        # Mandatory signature, transaction and bonding-curve proof remain in the worker.
        self.assertIn("fetch_confirmed_transaction", source)
        self.assertIn("_get_pump_curve_state", source)
        self.assertIn("confirmation_slot", source)


if __name__ == "__main__":
    unittest.main()
