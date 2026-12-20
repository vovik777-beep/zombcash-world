from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (
    ROOT
    / "supabase"
    / "migrations"
    / "20261220210000_sniper_bounded_launch_batch.sql"
).read_text(encoding="utf-8")
FEED = (ROOT / "runtime" / "sniper_launch_feed.py").read_text(encoding="utf-8")
HELIUS = (ROOT / "runtime" / "helius_standard_ws.py").read_text(encoding="utf-8")


class SniperFeedBatchPersistenceTests(unittest.TestCase):
    def test_launch_batch_rpc_is_bounded_and_preserves_single_event_validation(self):
        self.assertIn("sniper_launch_upsert_batch", MIGRATION)
        self.assertIn("jsonb_array_length(p_events) NOT BETWEEN 1 AND 16", MIGRATION)
        self.assertIn("PERFORM public.sniper_launch_upsert(v_event)", MIGRATION)

    def test_feed_uses_batch_rpcs_instead_of_single_event_http_writes(self):
        self.assertIn('"sniper_trade_upsert_batch"', FEED)
        self.assertIn('"sniper_launch_upsert_batch"', FEED)
        self.assertNotIn('rpc/sniper_trade_upsert"', FEED)
        self.assertNotIn('rpc/sniper_launch_upsert"', FEED)
        self.assertIn("maxsize=5000", FEED)
        self.assertIn("maxsize=2000", FEED)
        self.assertIn("persist_trade_event=persist_trade", FEED)
        self.assertIn("persist_trade_event=None", HELIUS)
        self.assertIn('await persist_trade_event(normalized_event, "helius")', HELIUS)
        self.assertNotIn("retrying events individually", HELIUS)


if __name__ == "__main__":
    unittest.main()
