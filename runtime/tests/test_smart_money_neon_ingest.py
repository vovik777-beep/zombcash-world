import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from smart_money_neon_ingest import (
    NEON_SMART_MONEY_RUNTIME_ENABLED,
    enqueue_smart_money_candidate,
    enqueue_smart_money_trade,
    normalize_observation,
    smart_money_neon_ingestion_worker,
)


class SmartMoneyNeonIngestionTests(unittest.TestCase):
    def test_neon_ingestion_is_hard_disabled_without_queueing(self):
        import asyncio
        self.assertFalse(NEON_SMART_MONEY_RUNTIME_ENABLED)
        event = {
            "mint": "So11111111111111111111111111111111111111112",
            "signature": "sig-disabled", "side": "buy",
            "solAmount": 0.1, "tokenAmount": 10, "trader": "wallet",
        }
        self.assertFalse(enqueue_smart_money_trade(event, source="helius"))
        self.assertFalse(enqueue_smart_money_candidate({"mint": event["mint"]}))
        state = {}
        asyncio.run(smart_money_neon_ingestion_worker(state))
        self.assertEqual(state["smartMoneyIngestionStatus"], "disabled_historical_only")
        self.assertEqual(state["smartMoneyIngestionQueue"], 0)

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
    def test_gmgn_fallback_remains_available_without_neon_enqueue(self):
        import asyncio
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

        class NoRequestSession:
            async def get(self, *args, **kwargs):
                raise AssertionError("DexScreener must not be called during backoff")

        previous = discovery.DEX_SOURCE_BACKOFF_UNTIL
        try:
            discovery.DEX_SOURCE_BACKOFF_UNTIL = discovery.time.monotonic() + 60
            result = asyncio.run(discovery._enrich_candidates(NoRequestSession(), bucket))
        finally:
            discovery.DEX_SOURCE_BACKOFF_UNTIL = previous

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["mint"], mint)
        self.assertIn("gmgn_smart_money", result[0]["source_keys"])
        self.assertEqual(result[0]["liquidity_usd"], 0)
        self.assertFalse(hasattr(discovery, "enqueue_smart_money_candidate"))


    def test_neon_workers_are_not_started_by_app(self):
        launch_feed = Path(__file__).resolve().parents[1] / "sniper_launch_feed.py"
        source = launch_feed.read_text(encoding="utf-8")
        self.assertNotIn("smart_money_neon_ingestion_worker", source)
        self.assertNotIn("smart_money_neon_shadow_worker", source)
        self.assertNotIn("sniper_smart_money_neon_ingestion_task", source)
        self.assertNotIn("sniper_smart_money_neon_task", source)


if __name__ == "__main__":
    unittest.main()
