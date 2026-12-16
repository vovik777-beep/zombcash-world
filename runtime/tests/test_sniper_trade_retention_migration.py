from pathlib import Path
import unittest


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261216180000_move_trade_pruning_off_hot_path.sql"
).read_text(encoding="utf-8")


class SniperTradeRetentionMigrationTests(unittest.TestCase):
    def test_trade_ingest_does_not_run_global_retention_deletes(self):
        upsert = MIGRATION.split(
            "CREATE OR REPLACE FUNCTION public.sniper_trade_prune", 1
        )[0]
        self.assertIn("CREATE OR REPLACE FUNCTION public.sniper_trade_upsert", upsert)
        self.assertIn("PERFORM public.sniper_paper_engine_process(v_mint)", upsert)
        self.assertNotIn("DELETE FROM sniper.token_trades", upsert)
        self.assertNotIn("OFFSET 100000", upsert)

    def test_retention_runs_in_bounded_batches_outside_ingestion(self):
        prune = MIGRATION.split(
            "CREATE OR REPLACE FUNCTION public.sniper_trade_prune", 1
        )[1]
        self.assertIn("DEFAULT 2000", prune)
        self.assertIn("LIMIT v_batch_size", prune)
        self.assertIn("received_at < pg_catalog.now() - interval '48 hours'", prune)
        self.assertIn("OFFSET 100000", prune)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_trade_prune(integer)", prune)
        self.assertIn("GRANT EXECUTE ON FUNCTION public.sniper_trade_prune(integer) TO service_role", prune)


if __name__ == "__main__":
    unittest.main()
