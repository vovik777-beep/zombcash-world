import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smart_money_neon_ingest import normalize_observation


class SmartMoneyNeonIngestionTests(unittest.TestCase):
    def test_normalizes_helius_style_event(self):
        row = normalize_observation({
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-1",
            "side": "buy",
            "solAmount": 0.25,
            "tokenAmount": 1000,
            "eventAt": 1797768000000,
            "trader": "wallet-1",
            "source": "helius_standard_ws",
        })
        self.assertIsNotNone(row)
        self.assertEqual(row["wallet"], "wallet-1")
        self.assertEqual(row["side"], "buy")
        self.assertEqual(row["sol_amount"], 0.25)
        self.assertEqual(row["source"], "helius_standard_ws")

    def test_normalizes_shrine_style_event(self):
        row = normalize_observation({
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-2",
            "side": "sell",
            "solAmount": 0.1,
            "tokenAmount": 500,
            "eventAt": datetime.now(timezone.utc).isoformat(),
            "trader": "wallet-2",
        }, source="shrine")
        self.assertIsNotNone(row)
        self.assertEqual(row["wallet"], "wallet-2")
        self.assertEqual(row["side"], "sell")

    def test_rejects_missing_wallet_or_invalid_amounts(self):
        base = {
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-3", "side": "buy",
            "solAmount": 0.1, "tokenAmount": 10,
        }
        self.assertIsNone(normalize_observation(base))
        base["trader"] = "wallet-3"
        base["solAmount"] = -1
        self.assertIsNone(normalize_observation(base))

    def test_rejects_invalid_mint_and_side(self):
        base = {
            "mint": "not-a-mint", "signature": "sig-4",
            "side": "buy", "solAmount": 0.1,
            "tokenAmount": 10, "trader": "wallet-4",
        }
        self.assertIsNone(normalize_observation(base))
        base["mint"] = "So11111111111111111111111111111111111111112"
        base["side"] = "transfer"
        self.assertIsNone(normalize_observation(base))


class SmartMoneyDiscoveryQueueTests(unittest.TestCase):
    def test_gmgn_fallback_is_queued_during_dex_backoff(self):
        import asyncio
        from unittest.mock import patch
        import sniper_discovery_feed as discovery

        mint = "So11111111111111111111111111111111111111112"
        bucket = {
            mint: {
                "sources": {"gmgn_smart_money"},
                "details": {
                    "gmgn_smart_money": {
                        "source_message_at": "2026-12-20T14:00:00+00:00",
                        "metrics": {"market_cap_usd": 120000},
                    }
                },
            }
        }
        queued = []

        class NoRequestSession:
            async def get(self, *args, **kwargs):
                raise AssertionError("DexScreener must not be called during backoff")

        previous = discovery.DEX_SOURCE_BACKOFF_UNTIL
        try:
            discovery.DEX_SOURCE_BACKOFF_UNTIL = discovery.time.monotonic() + 60
            with patch.object(discovery, "enqueue_smart_money_candidate", side_effect=queued.append):
                result = asyncio.run(discovery._enrich_candidates(NoRequestSession(), bucket))
        finally:
            discovery.DEX_SOURCE_BACKOFF_UNTIL = previous

        self.assertEqual(len(result), 1)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["mint"], mint)
        self.assertIn("gmgn_smart_money", queued[0]["source_keys"])
        self.assertEqual(queued[0]["liquidity_usd"], 0)


    def test_discovery_worker_does_not_call_legacy_supabase_smart_money_refresh(self):
        discovery = Path(__file__).resolve().parents[1] / "sniper_discovery_feed.py"
        source = discovery.read_text(encoding="utf-8")
        self.assertNotIn("rpc/sniper_smart_money_refresh", source)
        self.assertNotIn("_refresh_smart_money_phases", source)

    def test_ingestion_worker_is_cancelled_during_app_cleanup(self):
        launch_feed = Path(__file__).resolve().parents[1] / "sniper_launch_feed.py"
        source = launch_feed.read_text(encoding="utf-8")
        cleanup = source.split("async def cleanup(application: web.Application)", 1)[1]
        cleanup = cleanup.split("\n    async def list_launches", 1)[0]
        self.assertIn(
            'smart_money_neon_ingestion_task = application.get("sniper_smart_money_neon_ingestion_task")',
            cleanup,
        )
        task_list = cleanup.split("for running_task in", 1)[1]
        self.assertIn("smart_money_neon_ingestion_task", task_list)


if __name__ == "__main__":
    unittest.main()
