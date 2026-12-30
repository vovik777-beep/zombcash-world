import asyncio
import unittest
from unittest.mock import patch

from sniper_launch_feed import (
    _drain_pumpportal_session_tasks,
    _cancel_and_await_tasks,
    _run_trade_history_pruner,
    _pumpportal_reconnect_delay,
    _event_time_ms,
    _normalize_launch_event,
    _normalize_pumpdev_trade_event,
    _normalize_pumpportal_trade_event,
    _pumpdev_effective_api_key,
    PumpDevTradeHealth,
    _pumpdev_pending_add,
    _pumpdev_pending_take,
    _pumpdev_safe_subscription_limit,
    _pumpdev_subscription_should_rotate,
    _read_launch_monitoring_opt_in,
    _run_launch_monitoring_sync,
    _restore_launch_monitoring_opt_in,
    _safe_number,
    _dexscreener_pair_activity,
    _mark_first_launch_persisted,
    _enqueue_pre_launch_free_feed,
    _pre_launch_curve_address,
    _run_pre_launch_free_feed_worker,
    normalize_shrine_advanced_create_event,
    _shrine_create_transaction_matches_launchpad,
)


MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"



class PreLaunchCurveAddressNormalizationTests(unittest.TestCase):
    def test_pool_route_labels_are_never_treated_as_onchain_addresses(self):
        self.assertEqual(_pre_launch_curve_address({"pool": "pump"}), "")
        self.assertEqual(_pre_launch_curve_address({"bondingCurve": "pump", "pool": "raydium"}), "")

    def test_valid_curve_or_pool_address_is_preserved(self):
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        self.assertEqual(_pre_launch_curve_address({"bondingCurve": pool, "pool": "pump"}), pool)
        self.assertEqual(_pre_launch_curve_address({"pool": pool}), pool)


class ShrineLaunchpadTransactionProofTests(unittest.TestCase):
    def test_free_signature_lookup_is_bounded_and_checks_pool_history(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        worker = source[
            source.index("async def shrine_create_signature_lookup_worker"):
            source.index("async def shrine_advanced_create_worker")
        ]
        self.assertIn("dict.fromkeys((mint, expected_pool))", worker)
        self.assertIn("asyncio.gather(", worker)
        self.assertIn(")[:4]", worker)
        self.assertIn("timeout=1.5", worker)
        self.assertIn("_shrine_create_transaction_matches_launchpad(", worker)
        self.assertIn('launch_protocol != "PUMPFUN"', worker)
        self.assertIn("if not require_launchpad_proof and candidates:", worker)

    def test_requires_matching_mint_pool_program_and_slot(self):
        mint = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        from pre_launch_shredstream import SHRINE_LAUNCHPAD_CREATE_PROGRAMS
        program = SHRINE_LAUNCHPAD_CREATE_PROGRAMS["METEORA_DBC"]
        transaction = {
            "slot": 123,
            "meta": {"err": None, "loadedAddresses": {"writable": [pool], "readonly": []}},
            "transaction": {"message": {"accountKeys": [mint, program]}},
        }
        self.assertTrue(_shrine_create_transaction_matches_launchpad(
            transaction, mint=mint, pool=pool, protocol="METEORA_DBC", slot=123,
        ))
        self.assertFalse(_shrine_create_transaction_matches_launchpad(
            transaction, mint=mint, pool=pool, protocol="METEORA_DBC", slot=124,
        ))
        self.assertFalse(_shrine_create_transaction_matches_launchpad(
            transaction, mint=mint, pool=pool, protocol="BONK", slot=123,
        ))
        missing_pool = {
            "slot": 123, "meta": {"err": None},
            "transaction": {"message": {"accountKeys": [mint, program]}},
        }
        self.assertFalse(_shrine_create_transaction_matches_launchpad(
            missing_pool, mint=mint, pool=pool, protocol="METEORA_DBC", slot=123,
        ))


class ShrineAdvancedCreateEventTests(unittest.TestCase):
    def test_normalizes_signed_create_for_supported_launchpads(self):
        now_ms = 1788976012000
        base = {
            "action": "create", "protocol": "BONK", "launchpad": "BONK",
            "mint": MINT, "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "quoteMint": "So11111111111111111111111111111111111111112",
            "creator": "7ZbfkTHfyeMdXt98sdvJHT2kY9hrYntJm2A5aepK8ypn",
            "signature": "D"*88, "block": 445627693,
            "timestamp": now_ms/1000, "name": "Example", "symbol": "EX",
        }
        for protocol in ("PUMPFUN", "PUMPFUN_MAYHEM", "BONK", "STONKFUN", "METEORA_DBC"):
            event = normalize_shrine_advanced_create_event(
                dict(base, protocol=protocol), now_ms=now_ms,
            )
            self.assertIsNotNone(event)
            self.assertEqual(event["launchProtocol"], protocol)
            self.assertEqual(event["signature"], "D"*88)
            self.assertEqual(event["eventType"], "create")

    def test_rejects_non_create_missing_signature_or_stale_event(self):
        now_ms = 1788976012000
        base = {
            "action": "create", "protocol": "BONK", "mint": MINT,
            "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "quoteMint": "So11111111111111111111111111111111111111112",
            "signature": "D"*88, "block": 445627693, "timestamp": now_ms/1000,
        }
        self.assertIsNone(normalize_shrine_advanced_create_event(dict(base, action="buy"), now_ms=now_ms))
        self.assertIsNone(normalize_shrine_advanced_create_event(dict(base, signature=""), now_ms=now_ms))
        self.assertIsNone(normalize_shrine_advanced_create_event(dict(base, timestamp=(now_ms-31_000)/1000), now_ms=now_ms))


class TradeHistoryRetentionTests(unittest.IsolatedAsyncioTestCase):
    async def test_adaptive_retention_and_outage_backoff(self):
        responses = iter([
            {"ok": True, "deleted": 2000, "retention_hours": 3, "table_bytes": 123},
            {"ok": True, "deleted": 2, "retention_hours": 3},
            {"ok": True, "deleted": 0, "retention_hours": 3},
            ConnectionError("database unavailable"),
            None,
            {"ok": False},
            {"ok": True, "deleted": 2000},
            {"ok": True, "deleted": 2000, "retention_hours": 3},
        ])
        delays = []
        async def rpc(method, path, payload):
            self.assertEqual((method, path, payload),
                             ("POST", "rpc/sniper_trade_prune", {"p_batch_size": 2000}))
            value = next(responses)
            if isinstance(value, Exception):
                raise value
            return value
        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 8:
                raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await _run_trade_history_pruner(rpc, sleep=sleep)
        self.assertEqual(delays, [20, 60, 60, 120, 240, 300, 300, 20])

    async def test_database_circuit_defers_maintenance_without_rpc(self):
        calls = []
        delays = []
        async def rpc(*args, **kwargs):
            calls.append(args)
            return {"ok": True, "deleted": 2000, "retention_hours": 3}
        rpc.db_available = lambda: bool(delays)
        async def sleep(seconds):
            delays.append(seconds)
            if len(delays) == 2:
                raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await _run_trade_history_pruner(rpc, sleep=sleep)
        self.assertEqual(delays, [120, 20])
        self.assertEqual(len(calls), 1)

    async def test_cancelled_rpc_propagates_without_retry(self):
        async def rpc(*args, **kwargs):
            raise asyncio.CancelledError()
        async def sleep(seconds):
            self.fail("cancelled worker must not sleep or retry")
        with self.assertRaises(asyncio.CancelledError):
            await _run_trade_history_pruner(rpc, sleep=sleep)


class ApplicationTaskCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancels_and_awaits_parked_recovery_worker(self):
        shutdown_finished = asyncio.Event()

        async def parked_recovery_worker():
            try:
                await asyncio.sleep(30)
            finally:
                shutdown_finished.set()

        task = asyncio.create_task(parked_recovery_worker())
        await asyncio.sleep(0)
        await _cancel_and_await_tasks((task,))

        self.assertTrue(task.cancelled())
        self.assertTrue(shutdown_finished.is_set())


class PumpPortalSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_drains_done_failure_and_cancels_pending_task(self):
        async def fail():
            raise ConnectionResetError("closed transport")

        async def pending():
            await asyncio.sleep(30)

        failed = asyncio.create_task(fail())
        waiting = asyncio.create_task(pending())
        await asyncio.sleep(0)
        self.assertTrue(failed.done())
        self.assertFalse(waiting.done())
        await _drain_pumpportal_session_tasks((None, failed, waiting))
        self.assertTrue(waiting.cancelled())

    async def test_unexpected_error_remains_visible(self):
        async def fail():
            raise RuntimeError("unexpected")
        with self.assertLogs("zombcash.sniper.launches", level="WARNING") as messages:
            task = asyncio.create_task(fail())
            await asyncio.sleep(0)
            await _drain_pumpportal_session_tasks([task])
        self.assertTrue(any("subscription task stopped" in msg for msg in messages.output))


class SniperLaunchFeedTests(unittest.TestCase):
    def test_normalizes_new_token_event(self):
        event = _normalize_launch_event({
            "txType": "create", "mint": MINT, "name": "Test Launch",
            "symbol": "TEST", "traderPublicKey": "CreatorPublicKey",
            "signature": "TestSignature", "marketCapSol": 25.5,
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["mint"], MINT)
        self.assertEqual(event["eventType"], "create")
        self.assertEqual(event["creator"], "CreatorPublicKey")

    def test_accepts_migration_event(self):
        event = _normalize_launch_event({"txType": "complete", "mint": MINT, "pool": "PoolAddress"})
        self.assertEqual(event["eventType"], "complete")
        self.assertEqual(event["pool"], "PoolAddress")

    def test_keeps_creator_sol_spend_separate_from_initial_token_amount(self):
        event = _normalize_launch_event({
            "txType": "create", "mint": MINT,
            "initialBuy": 377547636.812866,
            "initialBuySol": 0.196,
        }, source="pumpdev")
        self.assertEqual(event["initialBuy"], 377547636.812866)
        self.assertEqual(event["creatorBuySol"], 0.196)

    def test_does_not_infer_creator_sol_spend_from_token_amount(self):
        event = _normalize_launch_event({
            "txType": "create", "mint": MINT,
            "initialBuy": 377547636.812866,
        }, source="pumpdev")
        self.assertEqual(event["initialBuy"], 377547636.812866)
        self.assertIsNone(event["creatorBuySol"])

    def test_reads_explicit_sol_amount_without_reusing_it_as_token_quantity(self):
        event = _normalize_launch_event({
            "txType": "create", "mint": MINT, "quoteMint": "So11111111111111111111111111111111111111112", "solAmount": 0.196,
        }, source="pumpdev")
        self.assertEqual(event["creatorBuySol"], 0.196)
        self.assertIsNone(event["initialBuy"])

    def test_does_not_treat_non_sol_quote_amount_as_sol_spend(self):
        event = _normalize_launch_event({
            "txType": "create", "mint": MINT,
            "quoteMint": "USDC_MINT", "solAmount": 0.196,
        }, source="pumpdev")
        self.assertIsNone(event["creatorBuySol"])

    def test_rejects_invalid_mint_and_non_launch_events(self):
        self.assertIsNone(_normalize_launch_event({"txType": "create", "mint": "bad"}))
        self.assertIsNone(_normalize_launch_event({"txType": "buy", "mint": MINT}))

    def test_dexscreener_finds_small_five_minute_impulse(self):
        pair = {
            "chainId": "solana",
            "baseToken": {"address": MINT, "name": "Impulse", "symbol": "IMP"},
            "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
            "pairAddress": "PairAddress",
            "liquidity": {"usd": 12000},
            "volume": {"h1": 18000},
            "txns": {"m5": {"buys": 8, "sells": 4}},
            "priceChange": {"m5": 4.2},
            "marketCap": 125000,
            "fdv": 180000,
        }
        item = _dexscreener_pair_activity(pair)
        self.assertIsNotNone(item)
        self.assertEqual(item["changeM5Pct"], 4.2)
        self.assertEqual(item["buysM5"], 8)
        self.assertEqual(item["marketCapUsd"], 125000)

    def test_dexscreener_prefilter_matches_relaxed_live_thresholds(self):
        pair = {
            "chainId": "solana",
            "baseToken": {"address": MINT},
            "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
            "liquidity": {"usd": 1500},
            "volume": {"h1": 750},
            "txns": {"m5": {"buys": 3, "sells": 2}},
            "priceChange": {"m5": 0.1},
        }
        self.assertIsNotNone(_dexscreener_pair_activity(pair))
        pair["txns"]["m5"] = {"buys": 2, "sells": 2}
        reasons = {}
        self.assertIsNone(_dexscreener_pair_activity(pair, reasons))
        self.assertEqual(reasons.get("buy_sell_ratio_below_1_25"), 1)

    def test_dexscreener_does_not_substitute_fdv_for_market_cap(self):
        pair = {
            "chainId": "solana",
            "baseToken": {"address": MINT},
            "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
            "pairAddress": "PairAddress",
            "liquidity": {"usd": 12000},
            "volume": {"h1": 18000},
            "txns": {"m5": {"buys": 8, "sells": 4}},
            "priceChange": {"m5": 4.2},
            "fdv": 180000,
        }
        item = _dexscreener_pair_activity(pair)
        self.assertIsNotNone(item)
        self.assertIsNone(item["marketCapUsd"])

    def test_dexscreener_rejects_thin_or_overextended_impulse(self):
        base = {
            "chainId": "solana",
            "baseToken": {"address": MINT},
            "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
            "liquidity": {"usd": 12000},
            "volume": {"h1": 18000},
            "txns": {"m5": {"buys": 8, "sells": 4}},
            "priceChange": {"m5": 22},
        }
        self.assertIsNone(_dexscreener_pair_activity(base))
        reasons = {}
        self.assertIsNone(_dexscreener_pair_activity(base, reasons))
        self.assertEqual(reasons.get("m5_change_above_20pct"), 1)
        thin = {**base, "liquidity": {"usd": 1000}, "priceChange": {"m5": 4}}
        self.assertIsNone(_dexscreener_pair_activity(thin))
        thin_reasons = {}
        self.assertIsNone(_dexscreener_pair_activity(thin, thin_reasons))
        self.assertEqual(thin_reasons.get("liquidity_below_1_5k"), 1)


    def test_normalizes_seconds_and_milliseconds(self):
        with patch("sniper_launch_feed.time.time", return_value=1700000050):
            self.assertEqual(_event_time_ms({"timestamp": 1700000000}), 1700000000000)
            self.assertEqual(_event_time_ms({"timestamp": 1700000000000}), 1700000000000)

    def test_rebases_stale_launch_timestamp_to_receive_time(self):
        with patch("sniper_launch_feed.time.time", return_value=1700000200):
            event = _normalize_launch_event({"txType": "create", "mint": MINT, "timestamp": 1700000000})
        self.assertEqual(event["eventAt"], 1700000200000)

    def test_preserves_recent_launch_timestamp(self):
        with patch("sniper_launch_feed.time.time", return_value=1700000050):
            event = _normalize_launch_event({"txType": "create", "mint": MINT, "timestamp": 1700000000})
        self.assertEqual(event["eventAt"], 1700000000000)

    def test_helius_standard_ws_is_separate_from_pumpportal_launch_worker(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn("helius_trade_worker", source)
        self.assertNotIn("logsSubscribe", source)
        self.assertIn("subscribeTokenTrade", source)  # both providers use per-mint subscriptions
        self.assertNotIn("HELIUS_API_KEY", source)
        self.assertNotIn("transactionSubscribe", source)

    def test_rejects_non_finite_numeric_values(self):
        self.assertIsNone(_safe_number(float("nan")))
        self.assertIsNone(_safe_number(float("inf")))

    def test_paper_engine_is_paused_without_trade_feed(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertNotIn("sniper_paper_engine_tick", source)
        self.assertNotIn("paper_engine_worker", source)
        self.assertIn('"paperEngineEnabled": False', source)
        self.assertIn('"paperEngineStatus": "waiting_for_trade_data_source"', source)


    def test_normalizes_pumpdev_sol_bonding_curve_trade(self):
        event = _normalize_pumpdev_trade_event({
            "txType": "buy", "mint": MINT, "signature": "sig123",
            "quoteMint": "So11111111111111111111111111111111111111112",
            "solAmount": 0.5, "tokenAmount": 1000000,
            "vSolInBondingCurve": 35, "vTokensInBondingCurve": 900000000,
            "marketCapSol": 40.5, "timestamp": 1743782400,
            "traderPublicKey": "TraderWallet",
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["side"], "buy")
        self.assertEqual(event["source"], "pumpdev")
        self.assertEqual(event["solAmount"], 0.5)
        self.assertEqual(event["tokenAmount"], 1)
        self.assertAlmostEqual(event["priceSol"], 0.5)
        self.assertEqual(event["vSolInBondingCurve"], 35)
        self.assertEqual(event["vTokensInBondingCurve"], 900)
        self.assertEqual(event["eventAt"], 1743782400000)

    def test_normalizes_pumpswap_using_effective_reserves(self):
        event = _normalize_pumpdev_trade_event({
            "txType": "sell", "mint": MINT, "signature": "sig456",
            "quoteMint": "So11111111111111111111111111111111111111112",
            "solAmount": 0.2, "tokenAmount": 400000,
            "source": "pumpswap", "poolEffectiveQuoteReserves": 85000000000,
            "poolBaseReserves": 206900000000000,
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["tokenAmount"], 0.4)
        self.assertEqual(event["vSolInBondingCurve"], 85)
        self.assertEqual(event["vTokensInBondingCurve"], 206900000)

    def test_normalizes_pumpportal_trade_event(self):
        event = _normalize_pumpportal_trade_event({
            "txType": "buy", "mint": MINT, "signature": "portalSig",
            "solAmount": 0.25, "tokenAmount": 500000,
            "vSolInBondingCurve": 32, "vTokensInBondingCurve": 800000000,
            "marketCapSol": 40, "timestamp": 1743782400,
            "traderPublicKey": "PortalTrader",
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["source"], "pumpportal")
        self.assertEqual(event["side"], "buy")
        self.assertEqual(event["tokenAmount"], 500000)
        self.assertAlmostEqual(event["priceSol"], 0.00000004)
        self.assertEqual(event["trader"], "PortalTrader")

    def test_rejects_non_sol_pumpportal_trade(self):
        payload = {
            "txType": "sell", "mint": MINT, "signature": "portalSig2",
            "quoteMint": "USDC", "solAmount": 0.1, "tokenAmount": 100,
            "vSolInBondingCurve": 30, "vTokensInBondingCurve": 900000000,
        }
        self.assertIsNone(_normalize_pumpportal_trade_event(payload))

    def test_rejects_non_sol_but_accepts_explicit_wsol_when_context_flag_is_false(self):
        base = {
            "txType": "buy", "mint": MINT, "signature": "sig789",
            "solAmount": 0.1, "tokenAmount": 1000,
            "vSolInBondingCurve": 30, "vTokensInBondingCurve": 900000000,
        }
        self.assertIsNone(_normalize_pumpdev_trade_event({**base, "quoteMint": "USDC"}))
        event = _normalize_pumpdev_trade_event({
            **base,
            "quoteMint": "So11111111111111111111111111111111111111112",
            "quoteContextResolved": False,
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["source"], "pumpdev")
        self.assertEqual(event["solAmount"], 0.1)

    def test_pumpdev_feed_is_opt_in_and_never_uses_trading_endpoint(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn("await launch_enabled.wait()", source)
        self.assertIn("PUMPDEV_API_KEY", source)
        self.assertIn("wss://pumpdev.io/ws", source)
        self.assertIn("subscribeNewToken", source)
        self.assertIn("subscribeTokenTrade", source)
        self.assertIn("5 live trade subscriptions", source)
        self.assertNotIn("4 live trade subscriptions", source)
        self.assertNotIn("/api/trade", source)
        self.assertIn('"pumpdevStatus": "connected_anonymous"', source)
        self.assertIn('"pumpdevStatus": "connected" if status == "ok" else "connected_free"', source)
        self.assertIn('"paperEngineEnabled": False', source)

    def test_pumpdev_uses_anonymous_free_tier_until_quota_reset(self):
        self.assertEqual(_pumpdev_effective_api_key("configured-key", now=1797724799), "")
        self.assertEqual(_pumpdev_effective_api_key("configured-key", now=1797724800), "configured-key")
        self.assertEqual(_pumpdev_effective_api_key("", now=1797000000), "")

    def test_pumpdev_subscription_limit_tracks_effective_tier(self):
        self.assertEqual(_pumpdev_safe_subscription_limit(False), 5)
        self.assertEqual(_pumpdev_safe_subscription_limit(True, "ok"), 20)
        self.assertEqual(_pumpdev_safe_subscription_limit(True, "free", "free"), 20)
        self.assertEqual(_pumpdev_safe_subscription_limit(True, "free", "anonymous"), 5)
        self.assertEqual(_pumpdev_safe_subscription_limit(True, "free"), 5)

    def test_pumpdev_rotates_quiet_subscriptions_but_keeps_active_trades(self):
        self.assertTrue(_pumpdev_subscription_should_rotate(0, 0, 10_000))
        self.assertFalse(_pumpdev_subscription_should_rotate(0, 9_000, 10_000))
        self.assertTrue(_pumpdev_subscription_should_rotate(0, 59_000, 60_000))
        self.assertTrue(_pumpdev_subscription_should_rotate(0, 0, 60_000))

    def test_free_tier_request_budget_is_conservative(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn("max_subs = subscription_limit", source)
        self.assertIn("heartbeat=30", source)
        self.assertIn("backoff = 30", source)
        # Ordinary transport outages reconnect quickly, but rate limits/auth
        # retain the conservative 120s+ delay and single socket.
        self.assertEqual(_pumpportal_reconnect_delay(5, 0, 429), (120, 240))
        self.assertEqual(_pumpportal_reconnect_delay(5, 60), (5, 10))
        self.assertIn("backoff = min(backoff * 2, 300)", source)
        self.assertEqual(_pumpportal_reconnect_delay(600, 0, 429), (600, 600))

    def test_pumpdev_worker_waits_for_website_opt_in(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        worker = source.split("async def pumpdev_trade_worker()", 1)[1].split("async def worker()", 1)[0]
        self.assertIn("while True:", worker)
        self.assertIn("await launch_enabled.wait()", worker)
        self.assertIn('os.getenv("PUMPDEV_API_KEY", "")', worker)
        self.assertIn("backoff = min(backoff * 2, 300)", worker)

class PumpDevTradeHealthTests(unittest.TestCase):
    def test_acknowledgements_are_not_trades_and_silence_is_reversible(self):
        health = PumpDevTradeHealth()
        self.assertFalse(health.evaluate(999))
        health.acknowledge(1000, 5)
        self.assertFalse(health.evaluate(1059))
        self.assertTrue(health.evaluate(1060))
        self.assertTrue(health.trade())
        self.assertFalse(health.evaluate(1061))
        self.assertFalse(health.trade())

    def test_known_quota_uses_short_bounded_probes_and_restores_on_real_trade(self):
        health = PumpDevTradeHealth(known_quota_exhausted=True)
        self.assertTrue(health.evaluate(100))
        self.assertEqual(health.subscription_capacity(100, 20), 2)
        self.assertEqual(health.subscription_capacity(129, 20), 2)
        self.assertEqual(health.subscription_capacity(130, 20), 0)
        self.assertEqual(health.subscription_capacity(279, 20), 0)
        self.assertEqual(health.subscription_capacity(280, 20), 2)
        self.assertTrue(health.trade())
        self.assertEqual(health.subscription_capacity(281, 20), 20)

    def test_few_or_rejected_subscriptions_do_not_mark_provider_silent(self):
        health = PumpDevTradeHealth()
        health.acknowledge(100, 0)
        health.acknowledge(110, 2)
        self.assertFalse(health.evaluate(300))
        health.trade()
        self.assertFalse(health.evaluate(600))


class SniperMonitoringRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_rpc_result_is_unknown_not_opt_out(self):
        async def fake_supabase(*args, **kwargs):
            return None
        self.assertIsNone(await _read_launch_monitoring_opt_in(fake_supabase))

    async def test_monitoring_sync_retries_after_outage_and_slows_when_active(self):
        event = asyncio.Event()
        requested = []
        delays = []
        async def sync(enabled, *, reconcile):
            requested.append((enabled, reconcile))
            # outage, explicit opt-out, confirmed opt-in, and opt-out again
            if len(requested) == 1:
                raise ConnectionError("outage")
            if len(requested) == 3:
                event.set()
            if len(requested) == 4:
                event.clear()
        async def sleep(delay):
            delays.append(delay)
            if len(delays) == 5:
                raise asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await _run_launch_monitoring_sync(sync, event, sleep=sleep)
        self.assertEqual(delays, [20, 20, 20, 120, 20])
        self.assertEqual(requested, [(True, True)] * 4)
        self.assertFalse(event.is_set())

    async def test_aggregate_opt_in_reads_true_without_user_data(self):
        async def fake_supabase(method, path, *, payload=None):
            return True
        self.assertTrue(await _read_launch_monitoring_opt_in(fake_supabase))

    async def test_aggregate_opt_in_fails_closed_on_database_error(self):
        async def fake_supabase(method, path, *, payload=None):
            raise RuntimeError("database unavailable")
        self.assertIsNone(await _read_launch_monitoring_opt_in(fake_supabase))

    async def test_restores_persisted_live_or_paper_opt_in(self):
        event = asyncio.Event()
        async def fake_supabase(method, path, *, payload=None):
            self.assertEqual(method, "POST")
            self.assertEqual(path, "rpc/sniper_any_launch_monitoring_enabled")
            return True
        restored = await _restore_launch_monitoring_opt_in(fake_supabase, event)
        self.assertTrue(restored)
        self.assertTrue(event.is_set())

    async def test_restores_live_opt_in_using_shared_aggregate(self):
        event = asyncio.Event()
        async def fake_supabase(method, path, *, payload=None):
            self.assertEqual(path, "rpc/sniper_any_launch_monitoring_enabled")
            return True
        self.assertTrue(await _restore_launch_monitoring_opt_in(fake_supabase, event))
        self.assertTrue(event.is_set())

    async def test_keeps_feeds_stopped_when_no_user_enabled(self):
        event = asyncio.Event()
        async def fake_supabase(method, path, *, payload=None):
            return False
        restored = await _restore_launch_monitoring_opt_in(fake_supabase, event)
        self.assertFalse(restored)
        self.assertFalse(event.is_set())

    async def test_startup_retries_transient_preference_failure_then_restores_live(self):
        event = asyncio.Event()
        calls = 0
        delays = []
        async def fake_supabase(method, path, *, payload=None):
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("temporary queue pressure")
            return True
        async def fake_sleep(delay):
            delays.append(delay)
        restored = await _restore_launch_monitoring_opt_in(
            fake_supabase, event, sleep=fake_sleep,
        )
        self.assertTrue(restored)
        self.assertTrue(event.is_set())
        self.assertEqual(calls, 3)
        self.assertEqual(delays, [0.35, 0.7])

    async def test_fails_closed_when_preference_lookup_fails(self):
        event = asyncio.Event()
        async def fake_supabase(method, path, *, payload=None):
            raise RuntimeError("database unavailable")
        restored = await _restore_launch_monitoring_opt_in(fake_supabase, event)
        self.assertFalse(restored)
        self.assertFalse(event.is_set())


    def test_paper_watchdog_suppresses_shared_supabase_backoff_noise(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn('supabase timeout backoff active', source)
        self.assertIn('any(marker in str(exc).lower()', source)
        self.assertIn('Paper position watchdog paused by shared Supabase circuit breaker', source)
        self.assertIn('log.warning("[Sniper] Paper position watchdog failed (%s)"', source)




class SubscriptionBacklogTests(unittest.TestCase):
    def test_pending_prefers_latest_and_deduplicates(self):
        pending = []
        _pumpdev_pending_add(pending, "old", 1000, 2000)
        _pumpdev_pending_add(pending, "new", 2000, 2000)
        _pumpdev_pending_add(pending, "old", 3000, 3000)
        self.assertEqual(_pumpdev_pending_take(pending, 3000), ("old", 3000))
        self.assertEqual(_pumpdev_pending_take(pending, 3000), ("new", 2000))

    def test_pending_keeps_watch_horizon_separate_from_buy_freshness(self):
        pending = []
        _pumpdev_pending_add(pending, "waiting", 0, 0)
        self.assertEqual(_pumpdev_pending_take(pending, 30000), ("waiting", 0))
        _pumpdev_pending_add(pending, "expired", 0, 0)
        self.assertIsNone(_pumpdev_pending_take(pending, 60000))


class PumpPortalReconnectTests(unittest.TestCase):
    def test_transport_recovers_fast_and_repeated_failures_back_off(self):
        self.assertEqual(_pumpportal_reconnect_delay(5, 45), (5, 10))
        self.assertEqual(_pumpportal_reconnect_delay(10, 2), (10, 20))
        self.assertEqual(_pumpportal_reconnect_delay(60, 2), (60, 60))

    def test_rate_limit_and_auth_failures_keep_long_backoff(self):
        for status in (401, 403, 429):
            self.assertEqual(_pumpportal_reconnect_delay(5, 45, status), (120, 240))
        self.assertEqual(_pumpportal_reconnect_delay(600, 0, 429), (600, 600))

class FirstLaunchEventWakeTests(unittest.TestCase):
    def test_paired_persistence_wakes_live_entry_only_after_both_rows(self):
        wake = asyncio.Event()
        state = {"_liveEntryWakeEvent": wake}
        self.assertFalse(_mark_first_launch_persisted(state, MINT, "sig-1", "capture"))
        self.assertFalse(wake.is_set())
        self.assertTrue(_mark_first_launch_persisted(state, MINT, "sig-1", "trade"))
        self.assertTrue(wake.is_set())
        self.assertEqual(state["firstLaunchEntryWakeSignals"], 1)
        self.assertNotIn((MINT, "sig-1"), state["_firstLaunchPersisted"])

    def test_first_launch_persistence_pairs_are_isolated_by_signature(self):
        state = {"_liveEntryWakeEvent": asyncio.Event()}
        self.assertFalse(_mark_first_launch_persisted(state, MINT, "sig-a", "capture"))
        self.assertFalse(_mark_first_launch_persisted(state, MINT, "sig-b", "trade"))
        self.assertFalse(state["_liveEntryWakeEvent"].is_set())
        self.assertTrue(_mark_first_launch_persisted(state, MINT, "sig-a", "trade"))
        self.assertTrue(state["_liveEntryWakeEvent"].is_set())

if __name__ == "__main__":
    unittest.main()

class PreLaunchQueueIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_handler_does_not_block_other_event_loop_tasks(self):
        queue = asyncio.Queue(maxsize=2)
        state = {}
        entered = asyncio.Event()
        release = asyncio.Event()
        async def slow_handler(launch, source):
            entered.set()
            await release.wait()
        async def settings():
            return {"pre_launch_entry": {"enabled": True}}
        started = asyncio.get_running_loop().time()
        self.assertTrue(_enqueue_pre_launch_free_feed(queue, {"mint": MINT, "signature": "D"*88, "eventType": "create"}, "pumpdev", state))
        self.assertLess(asyncio.get_running_loop().time() - started, 0.02)
        worker = asyncio.create_task(_run_pre_launch_free_feed_worker(queue, slow_handler, state, settings))
        await asyncio.wait_for(entered.wait(), 0.2)
        unrelated_task_progress = asyncio.Event()
        async def unrelated_task():
            unrelated_task_progress.set()
        await asyncio.wait_for(unrelated_task(), 0.05)
        self.assertTrue(unrelated_task_progress.is_set())
        worker.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await worker

    async def test_two_free_feed_workers_process_candidates_concurrently(self):
        queue = asyncio.Queue(maxsize=128)
        state = {}
        active = 0
        max_active = 0
        processed = []

        async def handler(launch, source):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            processed.append((launch["signature"], source))
            active -= 1

        async def settings():
            return {"pre_launch_entry": {"enabled": True}}

        self.assertTrue(_enqueue_pre_launch_free_feed(
            queue, {"mint": MINT, "signature": "D"*88, "eventType": "create"}, "pumpdev", state,
        ))
        self.assertTrue(_enqueue_pre_launch_free_feed(
            queue, {"mint": MINT, "signature": "E"*88, "eventType": "create"}, "pumpportal", state,
        ))
        self.assertTrue(_enqueue_pre_launch_free_feed(
            queue, {"mint": MINT, "signature": "F"*88, "eventType": "create"}, "shrine", state,
        ))
        workers = [
            asyncio.create_task(_run_pre_launch_free_feed_worker(queue, handler, state, settings))
            for _ in range(2)
        ]
        await asyncio.wait_for(queue.join(), 0.5)
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)

        self.assertEqual(len(processed), 3)
        self.assertEqual(max_active, 2)

    async def test_queue_full_is_nonblocking_and_counted(self):
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait(({}, "occupied"))
        state = {}
        started = asyncio.get_running_loop().time()
        accepted = _enqueue_pre_launch_free_feed(queue, {"mint": MINT, "signature": "D"*88, "eventType": "create"}, "pumpportal", state)
        self.assertFalse(accepted)
        self.assertLess(asyncio.get_running_loop().time() - started, 0.02)
        self.assertEqual(state["preLaunchFreeFeedQueueDrops"], 1)

    async def test_disabled_branch_drops_without_calling_handler(self):
        queue = asyncio.Queue()
        queue.put_nowait(({"mint": MINT, "signature": "sig"}, "pumpdev"))
        state = {}
        called = []
        async def handler(*args):
            called.append(args)
        async def settings():
            return {"pre_launch_entry": {"enabled": False}}
        worker = asyncio.create_task(_run_pre_launch_free_feed_worker(queue, handler, state, settings))
        await asyncio.wait_for(queue.join(), 0.2)
        worker.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await worker
        self.assertEqual(called, [])
        self.assertEqual(state["preLaunchFreeFeedDisabledDrops"], 1)


class FirstLaunchCaptureFreshnessTests(unittest.TestCase):
    def test_first_buy_capture_window_matches_database_ingest_tolerance(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn('<= 35_000]', source)
        self.assertNotIn('<= 25_000]', source)

    def test_shrine_workers_use_only_the_free_plan_socket_count(self):
        from pathlib import Path
        source = Path("sniper_launch_feed.py").read_text(encoding="utf-8")
        self.assertIn("for _ in range(SHRINE_SOCKET_SHARDS)", source)
        self.assertNotIn("for _ in range(2)]", source)
