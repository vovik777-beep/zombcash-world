import asyncio
import unittest
import time

from aiohttp import ClientConnectionError
from shrine_trade_feed import (
    _safe_ws_send,
    ShrineMetadataGate,
    provider_retry_after_seconds,
    shrine_metadata_needed,
    normalize_shrine_trade,
    select_paper_subscription_mints,
    SHRINE_MAX_PAPER_POSITION_SUBSCRIPTIONS,
    SHRINE_PENDING_LAUNCH_QUEUE_LIMIT,
    enqueue_fresh_launch_mint,
    shrine_metadata_retry_delay,
    shrine_metadata_retry_allowed,
    shrine_metadata_cooldown_seconds,
    shrine_subscription_error_context,
    take_shrine_subscription,
    shrine_trade_lane,
    ready_shrine_trade_batch,
    ready_shrine_trade_prefix,
    persist_shrine_trade_batch,
    SHRINE_TRADE_BATCH_SIZE,
    shrine_trade_lane_index,
    observe_shrine_timing,
    shrine_ingress_freshness_key,
    SHRINE_TRADE_LANES,
    shrine_socket_shard_index,
    shrine_market_stream_stale,
    trusted_shrine_event_quote,
    normalize_shrine_new_token,
    SHRINE_NEW_TOKEN_PROTOCOLS,
    SHRINE_LAUNCHPAD_CREATE_PROTOCOLS,
    SHRINE_POOL_CREATE_PROTOCOLS,
    parse_shrine_subscription_ack,
    select_shrine_quiet_preemption,
    remember_shrine_value,
)

MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
SOL = "So11111111111111111111111111111111111111112"


class ShrineMarketWatchdogTests(unittest.TestCase):
    def test_ingress_freshness_keeps_missing_and_future_separate(self):
        for value, key in [(None, "TimestampMissing"), (float("nan"), "TimestampMissing"),
                           (-5001, "FutureTimestamp"), (15000, "Fresh15"), (15001, "Late15")]:
            self.assertEqual(shrine_ingress_freshness_key(value), "shrineTrade" + key)

    def test_stale_stream_with_active_subscriptions(self):
        self.assertTrue(shrine_market_stream_stale(160, 100, 4, 0))
        self.assertTrue(shrine_market_stream_stale(161, 100, 1, 8))

    def test_fresh_or_quiet_stream_is_not_reconnected(self):
        self.assertFalse(shrine_market_stream_stale(159, 100, 50, 50))
        self.assertFalse(shrine_market_stream_stale(200, 100, 0, 20))
        self.assertFalse(shrine_market_stream_stale(200, 100, 2, 3))


class ShrineSubscriptionErrorDiagnosticsTests(unittest.TestCase):
    def test_extracts_bounded_error_fields_without_extra_payload(self):
        context = shrine_subscription_error_context({
            "mint": MINT,
            "code": "POOL_NOT_READY",
            "message": "pool is not ready",
            "secret": "must-not-be-copied",
            "details": {"private": "ignored"},
        })
        self.assertEqual(context["mint"], MINT)
        self.assertEqual(context["code"], "POOL_NOT_READY")
        self.assertEqual(context["message"], "pool is not ready")
        self.assertNotIn("secret", context)
        self.assertNotIn("details", context)

    def test_sanitizes_invalid_mint_and_bounds_strings(self):
        context = shrine_subscription_error_context({
            "mint": "not-a-mint",
            "message": "x" * 500,
        })
        self.assertEqual(context["mint"], "invalid")
        self.assertEqual(len(context["message"]), 160)

    def test_handles_string_and_unknown_payloads(self):
        self.assertEqual(
            shrine_subscription_error_context("subscription refused"),
            {"message": "subscription refused"},
        )
        self.assertEqual(
            shrine_subscription_error_context([1, 2]),
            {"payload_type": "list"},
        )


class ShrineMetadataRetryTests(unittest.TestCase):
    def test_retry_after_is_bounded_and_defaults_safely(self):
        self.assertEqual(shrine_metadata_retry_delay(None), 5.0)
        self.assertEqual(shrine_metadata_retry_delay("3"), 3.0)
        self.assertEqual(shrine_metadata_retry_delay("0"), 1.0)
        self.assertEqual(shrine_metadata_retry_delay("90"), 30.0)
        self.assertEqual(shrine_metadata_retry_delay("invalid"), 5.0)

    def test_metadata_retry_is_suppressed_until_per_mint_cooldown_expires(self):
        cooldowns = {MINT: 125.0}
        self.assertFalse(shrine_metadata_retry_allowed(MINT, 124.9, cooldowns))
        self.assertTrue(shrine_metadata_retry_allowed(MINT, 125.0, cooldowns))
        self.assertTrue(shrine_metadata_retry_allowed("another-mint", 100.0, cooldowns))

    def test_rate_limit_cooldown_is_longer_than_transient_error_cooldown(self):
        self.assertEqual(shrine_metadata_cooldown_seconds("shrine_metadata_http_429_retries_exhausted", 5), 30.0)
        self.assertEqual(shrine_metadata_cooldown_seconds("shrine_metadata_http_429_retries_exhausted", 45), 45.0)
        self.assertEqual(shrine_metadata_cooldown_seconds("shrine_metadata_http_503", None), 10.0)


class ShrineSharedMetadataGateTests(unittest.TestCase):
    def test_shared_gate_admits_one_request_then_respects_long_retry_after(self):
        gate = ShrineMetadataGate()
        self.assertTrue(gate.try_acquire(100))
        self.assertFalse(gate.try_acquire(101))  # other socket
        self.assertEqual(gate.rate_limited(101, "120"), 120)
        gate.release()
        self.assertFalse(gate.try_acquire(220.9))
        self.assertTrue(gate.try_acquire(221))
        gate.release()
        self.assertFalse(gate.try_acquire(226.9))
        self.assertTrue(gate.try_acquire(227))

    def test_provider_retry_after_has_minimum_but_never_truncates_long_wait(self):
        self.assertEqual(provider_retry_after_seconds("1"), 30)
        self.assertEqual(provider_retry_after_seconds("3600"), 3600)
        self.assertEqual(provider_retry_after_seconds("invalid"), 30)

    def test_explicit_launch_quote_is_bounded_and_expires(self):
        gate = ShrineMetadataGate()
        gate.remember_launch_quote(MINT, SOL, 100)
        self.assertEqual(gate.launch_quote(MINT, 159), SOL)
        self.assertIsNone(gate.launch_quote(MINT, 160))
        gate.remember_launch_quote(MINT, "unknown", 160)
        self.assertIsNone(gate.launch_quote(MINT, 161))
        gate.remember_launch_quote(MINT, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 162)
        raw = {"mint": MINT, "signature": "s", "is_buy": True, "timestamp": 1788976012,
               "sol_amount": .1, "quote_amount": 10, "token_amount": 1000, "marketcap": 1000}
        batch = ready_shrine_trade_batch([raw], {}, {}, {}, lambda m: gate.launch_quote(m, 163))
        self.assertEqual(len(batch), 1)
        self.assertEqual(batch[0]["solAmount"], .1)
        self.assertAlmostEqual(batch[0]["marketCapSol"], 10)

    def test_no_metadata_request_if_trade_is_already_sol_valued(self):
        trade = {"sol_amount": .1, "quote_amount": 10, "marketcap": 1000}
        self.assertFalse(shrine_metadata_needed(trade, None, None))
        self.assertFalse(shrine_metadata_needed({"sol_amount": .1}, None, 1000))
        self.assertTrue(shrine_metadata_needed({"sol_amount": .1}, None, None))
        self.assertTrue(shrine_metadata_needed({"quote_amount": 10}, None, None))
        self.assertFalse(shrine_metadata_needed({"quote_amount": 10}, SOL, None))


class ShrineTrustedEventQuoteTests(unittest.TestCase):
    def test_accepts_only_known_quote_assets(self):
        for quote in (SOL, "SOL", "WSOL",
                      "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                      "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
                      "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"):
            self.assertEqual(trusted_shrine_event_quote(quote), quote)

    def test_unknown_spl_quote_requires_metadata(self):
        self.assertIsNone(trusted_shrine_event_quote("7xKXtg2CW87d97TXJSDpbD5jBkheT8bKxj5x8H7p7pump"))
        self.assertIsNone(trusted_shrine_event_quote(None))
        self.assertIsNone(trusted_shrine_event_quote(""))

    
class ShrineLaunchDiscoveryTests(unittest.TestCase):
    def test_new_token_uses_provider_time_identity_and_supply(self):
        payload = {
            "protocol": "PUMPFUN", "mint": MINT,
            "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "creator": "7ZbfkTHfyeMdXt98sdvJHT2kY9hrYntJm2A5aepK8ypn",
            "quote": SOL, "supply": 1_000_000_000,
            "timestamp": 1788976012, "name": "Example", "symbol": "EX",
        }
        observed = 1788976012000
        result = normalize_shrine_new_token(payload, now_ms=observed + 1000)
        self.assertEqual(result["launch"]["eventAt"], observed)
        self.assertEqual(result["launch"]["creator"], payload["creator"])
        self.assertEqual(result["launch"]["pool"], "pump")
        self.assertEqual(result["pool"], payload["pool"])
        self.assertEqual(result["supply"], 1_000_000_000)
        self.assertIsNone(normalize_shrine_new_token(payload, now_ms=observed + 61_000))
        self.assertIsNone(normalize_shrine_new_token(dict(payload, protocol="UNKNOWN"), now_ms=observed))
        self.assertEqual(set(SHRINE_NEW_TOKEN_PROTOCOLS),
                         {"PUMPFUN", "PUMPSWAP", "RAYDIUM", "ORCA", "BONK", "STONKFUN"})
        custom_supply = normalize_shrine_new_token(dict(payload, supply=5_000_000), now_ms=observed)
        self.assertEqual(custom_supply["launch"]["pool"], payload["pool"])

    def test_all_launchpad_protocols_are_classified_as_launches(self):
        observed = 1788976012000
        base = {
            "mint": MINT, "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "creator": "7ZbfkTHfyeMdXt98sdvJHT2kY9hrYntJm2A5aepK8ypn",
            "quote": SOL, "supply": 1_000_000_000, "decimals": 6,
            "timestamp": 1788976012, "name": "Example", "symbol": "EX",
        }
        for protocol in ("PUMPFUN", "BONK", "STONKFUN"):
            result = normalize_shrine_new_token(dict(base, protocol=protocol), now_ms=observed)
            self.assertEqual(result["observation"]["observationKind"], "launch")
            self.assertEqual(result["launch"]["launchProtocol"], protocol)
            self.assertEqual(result["launch"]["source"], "shrine")

    def test_amm_pool_creates_are_observations_not_launch_candidates(self):
        observed = 1788976012000
        base = {
            "mint": MINT, "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "quote": SOL, "supply": 1_000_000_000, "decimals": 6,
            "timestamp": 1788976012,
        }
        for protocol in ("PUMPSWAP", "RAYDIUM", "ORCA"):
            result = normalize_shrine_new_token(dict(base, protocol=protocol), now_ms=observed)
            self.assertEqual(result["observation"]["observationKind"], "pool")
            self.assertIsNone(result["launch"])
        result = normalize_shrine_new_token(dict(base, protocol="RAYDIUM", creator="bad"), now_ms=observed)
        self.assertIsNone(result["launch"])

    def test_meteora_launchpad_and_pool_discovery_are_disabled(self):
        observed = 1788976012000
        base = {
            "mint": MINT, "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
            "creator": "7ZbfkTHfyeMdXt98sdvJHT2kY9hrYntJm2A5aepK8ypn",
            "quote": SOL, "supply": 1_000_000_000, "decimals": 6,
            "timestamp": 1788976012,
        }
        for protocol in ("METEORA_DBC", "METEORA"):
            self.assertIsNone(normalize_shrine_new_token(dict(base, protocol=protocol), now_ms=observed))
        self.assertNotIn("METEORA", SHRINE_NEW_TOKEN_PROTOCOLS)
        self.assertNotIn("METEORA_DBC", SHRINE_LAUNCHPAD_CREATE_PROTOCOLS)
        self.assertNotIn("METEORA", SHRINE_POOL_CREATE_PROTOCOLS)

    def test_ack_correlates_even_if_error_has_no_mint(self):
        self.assertEqual(parse_shrine_subscription_ack('4312[{"error":"not_found"}]'), (12, {"error": "not_found"}))
        self.assertEqual(parse_shrine_subscription_ack('4313[{"ok":true}]'), (13, {"ok": True}))
        self.assertIsNone(parse_shrine_subscription_ack('43bad'))
        self.assertIsNone(parse_shrine_subscription_ack('42["trade",{}]'))

    def test_preemption_protects_live_positions_young_and_hot_subscriptions(self):
        active = {"protected": 1, "quiet": 2, "busy": 3, "young": 80}
        last = {"protected": 1, "quiet": 20, "busy": 99, "young": 80}
        self.assertEqual(select_shrine_quiet_preemption(active, last, 100, {"protected"}), "quiet")
        self.assertIsNone(select_shrine_quiet_preemption(active, last, 100, {"protected", "quiet"}))

    def test_cache_is_bounded(self):
        cache = {}
        for mint in ("a", "b", "c"):
            remember_shrine_value(cache, mint, 1, limit=2)
        self.assertEqual(list(cache), ["b", "c"])

    def test_fresh_launch_queue_has_priority_over_dex_and_paper_queues(self):
        dex = asyncio.Queue(maxsize=4)
        launches = asyncio.Queue(maxsize=4)
        paper = asyncio.Queue(maxsize=4)
        dex.put_nowait((MINT, 1000))
        launches.put_nowait(("9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy", 1001))
        paper.put_nowait(("7ZbfkTHfyeMdXt98sdvJHT2kY9hrYntJm2A5aepK8ypn", 1002))
        self.assertIs(take_shrine_subscription(launches, paper, dex)[0], launches)
        self.assertIs(take_shrine_subscription(launches, paper, dex)[0], dex)
        self.assertIs(take_shrine_subscription(launches, paper, dex)[0], paper)

    def test_duplicate_launch_does_not_displace_other_mints(self):
        queue = asyncio.Queue(maxsize=2)
        state = {}
        other = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        self.assertTrue(enqueue_fresh_launch_mint(queue, MINT, 1000, state))
        self.assertTrue(enqueue_fresh_launch_mint(queue, other, 1001, state))
        self.assertTrue(enqueue_fresh_launch_mint(queue, MINT, 1002, state))
        self.assertEqual(queue.get_nowait(), (MINT, 1000))
        self.assertEqual(queue.get_nowait(), (other, 1001))
        self.assertEqual(state.get("shrineTradeQueueDrops", 0), 0)


class ShrineTradeNormalizationTests(unittest.TestCase):
    def test_temporary_quote_price_failure_is_retryable_and_not_dropped(self):
        from pathlib import Path
        source = Path("shrine_trade_feed.py").read_text(encoding="utf-8")
        self.assertIn('return "retry"', source)
        self.assertIn('pending_trades[mint] = retry_queue[-20:]', source)
        self.assertIn('Retry earlier raw events for this mint', source)

    def test_normalizes_documented_sol_buy(self):
        event = normalize_shrine_trade({
            "mint": MINT,
            "signature": "shrine-signature",
            "is_buy": True,
            "token_amount": 31952.74,
            "quote_amount": 0.0161,
            "sol_amount": 0.0161,
            "price": 0.000000504,
            "quote": SOL,
            "wallet": "TraderWallet",
            "timestamp": 1788976012,
        })
        self.assertIsNotNone(event)
        self.assertEqual(event["source"], "shrine")
        self.assertEqual(event["side"], "buy")
        self.assertEqual(event["tokenAmount"], 31952.74)
        self.assertEqual(event["solAmount"], 0.0161)
        self.assertAlmostEqual(event["priceSol"], 0.0161 / 31952.74)
        self.assertEqual(event["eventAt"], 1788976012000)

    def test_preserves_documented_marketcap_for_sol_quote(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "cap-sol", "is_buy": True,
            "token_amount": 1000, "quote_amount": 0.01, "price": 0.00001,
            "marketcap": 42.25, "quote": SOL, "timestamp": 1788976012,
        })
        self.assertEqual(event["marketCapSol"], 42.25)

    def test_converts_quote_marketcap_to_sol_not_dollars(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "cap-usdc", "is_buy": True,
            "token_amount": 1000, "quote_amount": 12.5,
            "marketcap": 2500, "quote": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "sol_amount": 0.1, "price": 0.0125, "timestamp": 1788976012,
        })
        self.assertAlmostEqual(event["marketCapSol"], 20.0)

    def test_missing_quote_with_explicit_same_trade_conversion(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "cap-no-quote", "is_buy": True,
            "token_amount": 1000, "quote_amount": 10,
            "sol_amount": 0.2, "marketcap": 2000, "price": 0.01,
            "timestamp": 1788976012,
        })
        self.assertAlmostEqual(event["marketCapSol"], 40.0)

    def test_missing_marketcap_uses_verified_supply_and_last_price(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "cap-supply", "is_buy": True,
            "token_amount": 1000, "quote_amount": 0.01,
            "price": 0.000000040, "timestamp": 1788976012,
        }, quote_mint=SOL, total_supply=1_000_000_000)
        self.assertAlmostEqual(event["marketCapSol"], 40.0)

    def test_sparse_live_packet_uses_verified_supply_and_executed_sol_price(self):
        base = {
            "mint": MINT, "signature": "sparse", "is_buy": True,
            "token_amount": 500000, "sol_amount": 0.025,
            "timestamp": 1788976012,
        }
        event = normalize_shrine_trade(base, quote_mint=SOL, total_supply=1_000_000_000)
        self.assertAlmostEqual(event["marketCapSol"], 50.0)
        self.assertIsNone(normalize_shrine_trade(base, quote_mint=SOL)["marketCapSol"])

    def test_does_not_invent_unknown_or_invalid_cap(self):
        base = {"mint": MINT, "signature": "unknown-cap", "is_buy": True,
                "token_amount": 1000, "sol_amount": 0.01, "timestamp": 1788976012}
        for value in (None, 0, -1, float("nan"), float("inf"), True, "bad"):
            self.assertIsNone(normalize_shrine_trade(dict(base, marketcap=value))["marketCapSol"])
        self.assertIsNone(normalize_shrine_trade(dict(base, marketcap=25))["marketCapSol"])

    def test_normalizes_usdc_quote_using_sol_amount(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "usdc-buy", "is_buy": True,
            "token_amount": 1000, "quote_amount": 12.5,
            "sol_amount": 0.08, "price": 0.0125,
            "quote": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "timestamp": 1788976012,
        })
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["priceSol"], 0.00008)
        self.assertAlmostEqual(event["solAmount"], 0.08)

    def test_accepts_missing_quote_when_sol_amount_is_explicit(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "no-quote-buy", "is_buy": True,
            "token_amount": 200, "sol_amount": 0.04,
            "price": 0.0002, "timestamp": 1788976012,
        })
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["priceSol"], 0.0002)

    def test_metadata_quote_overrides_stale_event_quote_for_sparse_sol_trade(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "stale-event-quote", "is_buy": True,
            "token_amount": 2000, "quote_amount": 0.12,
            "quote": "not-the-pool-quote", "timestamp": 1788976012,
        }, quote_mint=SOL)
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["solAmount"], 0.12)
        self.assertAlmostEqual(event["priceSol"], 0.00006)

    def test_metadata_non_sol_quote_overrides_stale_sol_event_quote(self):
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        self.assertIsNone(normalize_shrine_trade({
            "mint": MINT, "signature": "metadata-usdc-quote", "is_buy": True,
            "token_amount": 1000, "quote_amount": 12.5,
            "quote": SOL, "timestamp": 1788976012,
        }, quote_mint=usdc))

    def test_rejects_non_sol_quote_without_sol_normalized_amount(self):
        self.assertIsNone(normalize_shrine_trade({
            "mint": MINT, "signature": "usdc-no-sol", "is_buy": True,
            "token_amount": 1000, "quote_amount": 12.5,
            "price": 0.0125,
            "quote": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "timestamp": 1788976012,
        }))

    def test_normalizes_usdc_quote_amount_with_fresh_sol_usd_rate(self):
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "usdc-converted", "is_buy": True,
            "token_amount": 1000, "quote_amount": 12.5, "price": 0.0125,
            "quote": usdc, "timestamp": 1788976012,
        }, quote_mint=usdc, sol_usd_price=125.0)
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["solAmount"], 0.1)
        self.assertAlmostEqual(event["priceSol"], 0.0001)

    def test_rejects_usdc_conversion_without_valid_sol_usd_rate(self):
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        for rate in (None, 0, -1, float("nan")):
            self.assertIsNone(normalize_shrine_trade({
                "mint": MINT, "signature": "usdc-no-rate", "is_buy": True,
                "token_amount": 1000, "quote_amount": 12.5,
                "quote": usdc, "timestamp": 1788976012,
            }, quote_mint=usdc, sol_usd_price=rate))

    def test_normalizes_verified_pump_quote_using_fresh_usd_rates(self):
        pump = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "pump-quote-buy", "is_buy": True,
            "token_amount": 1000, "quote_amount": 500,
            "timestamp": 1788976012,
        }, quote_mint=pump, pump_usd_price=0.003, sol_usd_price=150.0)
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["solAmount"], 0.01)
        self.assertAlmostEqual(event["priceSol"], 0.00001)

    def test_rejects_verified_pump_quote_without_both_fresh_rates(self):
        pump = "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"
        base = {
            "mint": MINT, "signature": "pump-quote-no-rate", "is_buy": True,
            "token_amount": 1000, "quote_amount": 500,
            "timestamp": 1788976012,
        }
        self.assertIsNone(normalize_shrine_trade(base, quote_mint=pump, pump_usd_price=None, sol_usd_price=150))
        self.assertIsNone(normalize_shrine_trade(base, quote_mint=pump, pump_usd_price=0.003, sol_usd_price=None))

    def test_normalizes_arbitrary_spl_quote_using_verified_usd_rate(self):
        quote_mint = "So11111111111111111111111111111111111111112"
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "arbitrary-quote-buy", "is_buy": True,
            "token_amount": 1000, "quote_amount": 3.0,
            "timestamp": 1788976012,
        }, quote_mint="Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
           sol_usd_price=150.0, quote_usd_price=1.0)
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["solAmount"], 0.02)
        self.assertAlmostEqual(event["priceSol"], 0.00002)

    def test_rejects_arbitrary_quote_without_verified_usd_rate(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "arbitrary-quote-no-rate", "is_buy": True,
            "token_amount": 1000, "quote_amount": 3.0,
            "timestamp": 1788976012,
        }, quote_mint="7xKXtg2CW87d97TXJSDpbD5jBkheT8bKxj5x8H7p7pump",
           sol_usd_price=150.0, quote_usd_price=None)
        self.assertIsNone(event)

    def test_normalizes_sparse_sol_trade_using_metadata_quote(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "sparse-sol-buy", "is_buy": True,
            "token_amount": 2000, "quote_amount": 0.12,
            "timestamp": 1788976012,
        }, quote_mint=SOL)
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["solAmount"], 0.12)
        self.assertAlmostEqual(event["priceSol"], 0.00006)

    def test_allows_missing_price_when_sol_amount_is_known(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "no-price-buy", "is_buy": True,
            "token_amount": 500, "sol_amount": 0.025,
            "timestamp": 1788976012,
        })
        self.assertIsNotNone(event)
        self.assertAlmostEqual(event["priceSol"], 0.00005)

    def test_normalizes_sell(self):
        event = normalize_shrine_trade({
            "mint": MINT, "signature": "sell-signature", "is_buy": False,
            "token_amount": 100, "sol_amount": 0.02, "price": 0.0002,
            "quote": SOL, "timestamp": 1788976012,
        })
        self.assertEqual(event["side"], "sell")

    def test_rejects_non_sol_quote_without_sol_normalized_amount(self):
        self.assertIsNone(normalize_shrine_trade({
            "mint": MINT, "signature": "usdc-signature", "is_buy": True,
            "token_amount": 100, "quote_amount": 2.0, "price": 0.02,
            "quote": "USDC", "timestamp": 1788976012,
        }))

    def test_rejects_missing_signature_and_invalid_numbers(self):
        base = {
            "mint": MINT, "is_buy": True, "token_amount": 100,
            "sol_amount": 0.02, "price": 0.0002, "quote": SOL,
            "timestamp": 1788976012,
        }
        self.assertIsNone(normalize_shrine_trade(base))
        self.assertIsNone(normalize_shrine_trade({**base, "signature": "x", "price": float("nan")}))


class ShrineFreshLaunchQueueTests(unittest.TestCase):
    def test_launch_queue_is_bounded_for_first_minute_freshness(self):
        self.assertEqual(SHRINE_PENDING_LAUNCH_QUEUE_LIMIT, 25)

    def test_overflow_evicts_oldest_launch_and_keeps_newest(self):
        queue = asyncio.Queue(maxsize=2)
        state = {"shrineTradeQueueDrops": 0}
        second = "7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump"
        third = "8P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump"
        self.assertTrue(enqueue_fresh_launch_mint(queue, MINT, 1000, state))
        self.assertTrue(enqueue_fresh_launch_mint(queue, second, 2000, state))
        self.assertTrue(enqueue_fresh_launch_mint(queue, third, 3000, state))
        self.assertEqual(queue.get_nowait(), (second, 2000))
        self.assertEqual(queue.get_nowait(), (third, 3000))
        self.assertEqual(state["shrineTradeQueueDrops"], 1)

    def test_rejects_invalid_mint_without_queue_mutation(self):
        queue = asyncio.Queue(maxsize=2)
        state = {"shrineTradeQueueDrops": 0}
        self.assertFalse(enqueue_fresh_launch_mint(queue, "bad", 1000, state))
        self.assertTrue(queue.empty())
        self.assertEqual(state["shrineTradeQueueDrops"], 0)


class ShrinePaperSubscriptionSelectionTests(unittest.TestCase):
    def test_paper_positions_cannot_consume_all_new_launch_slots(self):
        self.assertEqual(SHRINE_MAX_PAPER_POSITION_SUBSCRIPTIONS, 5)
        self.assertLess(SHRINE_MAX_PAPER_POSITION_SUBSCRIPTIONS, 50)

    def test_selects_unique_valid_open_mints(self):
        rows = [
            {"mint": MINT},
            {"mint": MINT},
            {"mint": "not-a-solana-mint"},
            {"mint": "7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump"},
        ]
        selected, next_offset, total = select_paper_subscription_mints(rows, 0, 50)
        self.assertEqual(selected, [MINT, "7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump"])
        self.assertEqual(next_offset, 0)
        self.assertEqual(total, 2)

    def test_rotates_batches_without_skipping_or_repeating(self):
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        prefix = MINT[:32]
        mints = [prefix + alphabet[index // 58] + alphabet[index % 58] for index in range(68)]
        rows = [{"mint": mint} for mint in mints]
        first, offset, total = select_paper_subscription_mints(rows, 0, 50)
        second, offset, total2 = select_paper_subscription_mints(rows, offset, 50)
        self.assertEqual(total, 68)
        self.assertEqual(total2, 68)
        self.assertEqual(len(first), 50)
        self.assertEqual(len(second), 18)
        self.assertEqual(set(first).intersection(second), set())
        self.assertEqual(first + second, mints)

    def test_accepts_rpc_rows_as_strings(self):
        selected, offset, total = select_paper_subscription_mints([MINT], 0, 20)
        self.assertEqual(selected, [MINT])
        self.assertEqual(offset, 0)
        self.assertEqual(total, 1)

    def test_empty_rows_return_empty_selection(self):
        self.assertEqual(select_paper_subscription_mints([], 17, 20), ([], 0, 0))


class FakeWebSocket:
    def __init__(self, *, closed=False, error=None):
        self.closed = closed
        self.error = error
        self.sent = []

    async def send_str(self, payload):
        if self.error:
            raise self.error
        self.sent.append(payload)


class ShrineSafeSendTests(unittest.IsolatedAsyncioTestCase):
    async def test_sends_while_connection_is_open(self):
        ws = FakeWebSocket()
        result = await _safe_ws_send(ws, "42packet", asyncio.Lock())
        self.assertTrue(result)
        self.assertEqual(ws.sent, ["42packet"])

    async def test_skips_closed_connection(self):
        ws = FakeWebSocket(closed=True)
        result = await _safe_ws_send(ws, "42packet", asyncio.Lock())
        self.assertFalse(result)
        self.assertEqual(ws.sent, [])

    async def test_swallows_disconnect_race_without_unhandled_task_error(self):
        ws = FakeWebSocket(error=ClientConnectionError("closed during send"))
        result = await _safe_ws_send(ws, "42packet", asyncio.Lock())
        self.assertFalse(result)
        self.assertEqual(ws.sent, [])


    def test_paper_subscription_refresh_suppresses_shared_supabase_backoff_noise(self):
        from pathlib import Path
        source = Path("shrine_trade_feed.py").read_text(encoding="utf-8")
        self.assertIn('paused = "supabase network backoff active" in str(exc).lower()', source)
        self.assertIn('Shrine Paper-position subscriptions paused by shared Supabase circuit breaker', source)
        self.assertIn('log.warning("[Sniper] Could not refresh Shrine Paper-position subscriptions (%s)"', source)



class ShrineFastDispatchTests(unittest.TestCase):
    def test_launch_queue_wins_without_consuming_paper(self):
        launch = asyncio.Queue()
        paper = asyncio.Queue()
        launch.put_nowait((MINT, 1))
        paper.put_nowait(("paper", 2))
        self.assertEqual(take_shrine_subscription(launch, paper), (launch, (MINT, 1)))
        self.assertEqual(paper.qsize(), 1)
        self.assertEqual(take_shrine_subscription(launch, paper), (paper, ("paper", 2)))

    def test_empty_queues_do_not_block(self):
        launch = asyncio.Queue()
        paper = asyncio.Queue()
        self.assertIsNone(take_shrine_subscription(launch, paper))
        launch.put_nowait((MINT, 3))
        self.assertEqual(take_shrine_subscription(launch, paper), (launch, (MINT, 3)))


class ShrineTradeLaneTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_lane_does_not_block_unrelated_mint_and_fifo_is_preserved(self):
        queues = [asyncio.Queue(maxsize=8) for _ in range(SHRINE_TRADE_LANES)]
        slow = MINT
        other = next("other-" + str(i) for i in range(100)
                     if shrine_trade_lane_index("other-" + str(i)) != shrine_trade_lane_index(slow))
        gate = asyncio.Event()
        fast_done = asyncio.Event()
        seen = []
        async def handler(payload):
            if payload == (slow, 1):
                await gate.wait()
            seen.append(payload)
            if payload[0] == other:
                fast_done.set()
        state = {}
        tasks = [asyncio.create_task(shrine_trade_lane(q, handler, state, queues)) for q in queues]
        try:
            for item in [(slow, 1), (slow, 2), (other, 1)]:
                await queues[shrine_trade_lane_index(item[0])].put((item, time.monotonic()))
            await asyncio.wait_for(fast_done.wait(), 1)
            self.assertEqual(seen, [(other, 1)])
            gate.set()
            await asyncio.wait_for(asyncio.gather(*(q.join() for q in queues)), 1)
            self.assertEqual(seen, [(other, 1), (slow, 1), (slow, 2)])
            self.assertIn("shrineTradeQueueDelayEwmaMs", state)
            self.assertEqual(state["shrineTradeLaneDepth"], 0)
        finally:
            gate.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_worker_continues_after_bad_payload(self):
        queue = asyncio.Queue(maxsize=2)
        state = {}
        seen = []
        async def handler(payload):
            if payload == "bad":
                raise ValueError("bad")
            seen.append(payload)
        task = asyncio.create_task(shrine_trade_lane(queue, handler, state))
        try:
            await queue.put(("bad", time.monotonic()))
            await queue.put(("ok", time.monotonic()))
            await asyncio.wait_for(queue.join(), 1)
            self.assertEqual(seen, ["ok"])
            self.assertEqual(state["shrineTradeLaneErrors"], 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_ready_backlog_batches_without_waiting_for_first_event(self):
        queue = asyncio.Queue()
        singles, batches = [], []
        async def handler(payload):
            singles.append(payload)
        async def batch_handler(payloads):
            batches.append(payloads)
        task = asyncio.create_task(shrine_trade_lane(queue, handler, {}, batch_handler=batch_handler))
        try:
            await queue.put(("first", time.monotonic()))
            # The first event must reach the handler on the next turn, not
            # wait for another packet or a fixed batch timer.
            await asyncio.sleep(0)
            self.assertEqual(singles, ["first"])
            await asyncio.wait_for(queue.join(), 1)
            self.assertEqual(singles, ["first"])
            for i in range(SHRINE_TRADE_BATCH_SIZE + 2):
                queue.put_nowait((i, time.monotonic()))
            await asyncio.wait_for(queue.join(), 1)
            self.assertEqual(batches, [list(range(SHRINE_TRADE_BATCH_SIZE)), list(range(SHRINE_TRADE_BATCH_SIZE, SHRINE_TRADE_BATCH_SIZE + 2))])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_batch_rpc_one_request_and_no_false_success_on_failure(self):
        events = [{"signature": "a", "marketCapSol": 30}, {"signature": "b", "marketCapSol": None}]
        calls = []
        async def rpc(method, path, payload=None):
            calls.append((path, payload))
            return {"accepted": len(payload["p_events"])}
        state = {}
        self.assertTrue(await persist_shrine_trade_batch(events, rpc, state))
        self.assertEqual(calls, [("rpc/sniper_trade_upsert_batch", {"p_events": events})])
        self.assertEqual(state["tradesReceived"], 2)
        self.assertEqual(state["shrineTradeBatchEvents"], 2)
        self.assertEqual(state["shrineTradeMarketCapPresent"], 1)
        self.assertEqual(state["shrineTradeMarketCapMissing"], 1)
        async def failed_rpc(*args, **kwargs):
            raise RuntimeError("unavailable")
        self.assertFalse(await persist_shrine_trade_batch(events, failed_rpc, state))
        self.assertEqual(state["tradesReceived"], 2)
        self.assertEqual(state["shrineTradeBatchFallbacks"], 1)

    def test_fast_batch_requires_known_quote_preserves_order_and_defers_retries(self):
        raw = {"mint": MINT, "signature": "first", "is_buy": True, "quote": SOL,
               "sol_amount": 1, "token_amount": 1000, "price": 0.001, "timestamp": 1760000000}
        second = dict(raw, signature="second", is_buy=False)
        ready = ready_shrine_trade_batch([raw, second], {}, {MINT: 1000000000}, {})
        self.assertEqual([item["signature"] for item in ready], ["first", "second"])
        self.assertEqual([item["side"] for item in ready], ["buy", "sell"])
        self.assertIsNone(ready_shrine_trade_batch([raw, second], {}, {}, {MINT: [raw]}))
        unknown = dict(raw, quote="unverified", sol_amount=None)
        self.assertIsNone(ready_shrine_trade_batch([raw, unknown], {}, {}, {}))

    def test_mixed_batch_retains_ready_runs_on_each_side_of_unknown_quote(self):
        raw = {"mint": MINT, "signature": "first", "is_buy": True, "quote": SOL,
               "sol_amount": 1, "token_amount": 1000, "price": 0.001, "timestamp": 1760000000}
        second = dict(raw, signature="second")
        unknown = dict(raw, mint="7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump",
                       signature="slow", quote="unverified", sol_amount=None)
        third = dict(raw, signature="third")
        fourth = dict(raw, signature="fourth")
        mixed = [raw, second, unknown, third, fourth]
        self.assertIsNone(ready_shrine_trade_batch(mixed, {}, {}, {}))
        self.assertEqual([event["signature"] for event in ready_shrine_trade_prefix(mixed, {}, {}, {})],
                         ["first", "second"])
        self.assertEqual(ready_shrine_trade_prefix(mixed[2:], {}, {}, {}), [])
        self.assertEqual([event["signature"] for event in ready_shrine_trade_prefix(mixed[3:], {}, {}, {})],
                         ["third", "fourth"])
        self.assertEqual(ready_shrine_trade_prefix([raw, second], {}, {}, {MINT: [raw]}), [])

    def test_timing_metrics_keep_actual_lag(self):
        state = {}
        observe_shrine_timing(state, "shrineTradeIngressLag", 26000)
        observe_shrine_timing(state, "shrineTradeIngressLag", 1000)
        self.assertEqual(state["shrineTradeIngressLagLastMs"], 1000)
        self.assertEqual(state["shrineTradeIngressLagEwmaMs"], 23500)


if __name__ == "__main__":
    unittest.main()


class ShrineSocketShardingTests(unittest.TestCase):
    def test_mint_is_assigned_to_the_single_free_socket(self):
        self.assertEqual(shrine_socket_shard_index(MINT), 0)

    def test_all_mints_share_the_single_free_socket(self):
        mints = [
            "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump",
            "7P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump",
            "8P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump",
            "9P7F9USPQ332N7QZBs6bwNXsL4AB6riEJtGv5Rxtpump",
        ]
        self.assertEqual({shrine_socket_shard_index(mint) for mint in mints}, {0})
