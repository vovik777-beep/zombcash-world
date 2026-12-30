"""Tests of the actual production helpers without importing network clients."""
import ast
import asyncio
import logging
import re
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from sniper_signal_capture import SignalCapturePolicy, PRE_LAUNCH_MAX_MINTS

ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT/"runtime"
SQL = (ROOT/"supabase/migrations/20261228130000_sniper_pre_launch_bounded_pipeline.sql").read_text()
MINT = "A"*32
CREATOR = "B"*32
TRADER = "C"*32
SIG = "D"*88


def extract_helpers(filename, names, extra=None):
    source = (RUNTIME/filename).read_text()
    tree = ast.parse(source)
    nodes = [n for n in tree.body if (
        isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names
    ) or (isinstance(n,ast.Assign) and any(
        isinstance(t,ast.Name) and t.id.startswith("PRE_LAUNCH_") for t in n.targets
    ))]
    ns = dict(asyncio=asyncio,re=re,time=time,log=logging.getLogger(__name__))
    ns.update(extra or {})
    exec(compile(ast.Module(body=nodes,type_ignores=[]),filename,"exec"),ns)
    return ns


def launch(now, **kw):
    return dict(mint=MINT,creator=CREATOR,signature=SIG,eventType="create",eventAt=now,source="pumpdev",**kw)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ns = extract_helpers("sniper_launch_feed.py",{"_enqueue_pre_launch_free_feed","_run_pre_launch_free_feed_worker"})
        self.enqueue = self.ns["_enqueue_pre_launch_free_feed"]
        self.now = int(time.time()*1000)
        self.queue = asyncio.Queue(maxsize=32)
        self.state = {}

    def test_shrine_new_token_pool_is_used_as_prelaunch_curve_address(self):
        ns = extract_helpers("sniper_launch_feed.py", {"_pre_launch_curve_address"})
        self.assertEqual(
            ns["_pre_launch_curve_address"]({
                "mint": MINT, "pool": "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy", "launchProtocol": "METEORA_DBC",
            }),
            "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy",
        )
        self.assertEqual(
            ns["_pre_launch_curve_address"]({"bondingCurve": MINT, "pool": "Pool222"}),
            MINT,
        )
        self.assertEqual(ns["_pre_launch_curve_address"](None), "")

    async def test_dedupe_across_providers_original_time_and_stale_events(self):
        data=launch(self.now-1000)
        self.assertTrue(self.enqueue(self.queue,data,"pumpdev",self.state))
        self.assertFalse(self.enqueue(self.queue,data,"pumpportal",self.state))
        item=await self.queue.get()
        self.assertEqual(item[0]["_preLaunchReceivedAtMs"],self.now-1000)
        self.assertEqual(self.state["preLaunchFreeFeedDuplicateDrops"],1)
        within_window = {**data,"signature":"E"*88,"eventAt":self.now-16000}
        self.assertTrue(self.enqueue(self.queue,within_window,"pumpdev",self.state))
        self.queue.get_nowait()
        stale = {**data,"signature":"F"*88,"eventAt":self.now-31000}
        self.assertFalse(self.enqueue(self.queue,stale,"pumpdev",self.state))
        self.assertFalse(self.enqueue(self.queue,{**data,"eventType":"migration"},"pumpdev",self.state))
        self.assertFalse(self.enqueue(self.queue,{**data,"signature":"invalid"},"pumpportal",self.state))

    async def test_full_queue_does_not_block_or_add_backlog(self):
        q=asyncio.Queue(maxsize=1)
        self.assertTrue(self.enqueue(q,launch(self.now),"pumpportal",self.state))
        self.assertFalse(self.enqueue(q,{**launch(self.now),"signature":"E"*88},"pumpdev",self.state))
        self.assertEqual(q.qsize(),1)

    async def test_capacity_and_disabled_do_not_call_handler(self):
        handler=AsyncMock()
        for enabled,allowed in [(False,True),(True,False)]:
            q=asyncio.Queue()
            self.assertTrue(self.enqueue(q,launch(self.now),"pumpdev",{}))
            settings=AsyncMock(return_value={"pre_launch_entry":{"enabled":enabled}})
            admission=AsyncMock(return_value=allowed)
            task=asyncio.create_task(self.ns["_run_pre_launch_free_feed_worker"](q,handler,{},settings,admission))
            await asyncio.wait_for(q.join(),1)
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            if not enabled:
                admission.assert_not_awaited()
        handler.assert_not_awaited()


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.now=1_000_000
        self.state={"firstBuyOnlyEnabled":True,"discoverySourceSettings":{"pre_launch_entry":{"enabled":True}}}
        self.capture=SignalCapturePolicy(self.state,lambda *_:True,now_ms=lambda:self.now)

    def buy(self, **kw):
        return {**dict(mint=MINT,trader=TRADER,signature=SIG,eventAt=self.now,
                       side="buy",solAmount=0.4,tokenAmount=100,priceSol=0.004),**kw}

    def test_independent_buy_only_bounded_and_not_global_tape(self):
        self.assertFalse(self.capture.raw_wanted(MINT))
        self.assertTrue(self.capture.register_pre_launch(launch(self.now)))
        self.assertTrue(self.capture.needs_subscription(MINT))
        self.assertFalse(self.capture.pre_launch_buy_wanted(self.buy(side="sell"),claim=True))
        self.assertFalse(self.capture.pre_launch_buy_wanted(self.buy(trader=CREATOR),claim=True))
        self.assertTrue(self.capture.pre_launch_buy_wanted(self.buy(),claim=True))
        self.assertFalse(self.capture.pre_launch_buy_wanted(self.buy(),claim=True))
        self.assertTrue(self.capture.pre_launch_buy_wanted(self.buy()))
        self.assertFalse(self.capture.raw_wanted(MINT))
        self.now+=15001
        self.assertTrue(self.capture.pre_launch_window_open(MINT))
        self.now+=15000
        self.assertFalse(self.capture.pre_launch_buy_wanted(self.buy(),claim=True))
        self.assertFalse(self.capture.needs_subscription(MINT))

    def test_duplicate_never_extends_and_disabled_stops_extra_capture(self):
        self.assertTrue(self.capture.register_pre_launch(launch(self.now)))
        until=self.capture.pre_launch[MINT][0]
        self.now+=1000
        self.assertTrue(self.capture.register_pre_launch(launch(self.now)))
        self.assertEqual(self.capture.pre_launch[MINT][0],until)
        self.state["discoverySourceSettings"]["pre_launch_entry"]["enabled"]=False
        self.assertFalse(self.capture.pre_launch_buy_wanted(self.buy(),claim=True))
        self.assertFalse(self.capture.needs_subscription(MINT))

    def test_window_count_is_bounded(self):
        for i in range(PRE_LAUNCH_MAX_MINTS):
            self.assertTrue(self.capture.register_pre_launch({**launch(self.now),"mint":"ABCDEFGHJKLMNPQRSTUVWXYZ"[i]*32}))
        self.assertFalse(self.capture.register_pre_launch({**launch(self.now),"mint":"Z"*32}))
        self.assertEqual(len(self.capture.pre_launch),PRE_LAUNCH_MAX_MINTS)


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_chain_evidence_and_batch_remaining(self):
        sigs=["D"*88,"E"*88,"F"*88]
        rows=[{"creation_signature":sig,"creation_slot":i+1} for i,sig in enumerate(sigs)]
        status={"slot":1,"confirmationStatus":"confirmed","err":None}
        state={"_preLaunchConfirmedStatuses":{sigs[0]:(time.monotonic(),status)}}
        rpc=AsyncMock(return_value={"value":[None,{"slot":3,"confirmationStatus":"confirmed","err":None}]})
        ns=extract_helpers("pre_launch_shredstream.py",{"_pre_launch_batch_statuses"},{"_solana_rpc_call":rpc})
        result=await ns["_pre_launch_batch_statuses"](rows,state)
        rpc.assert_awaited_once_with("getSignatureStatuses",[sigs[1:],{"searchTransactionHistory":True}])
        self.assertEqual(result[sigs[0]],status)
        self.assertIsNone(result[sigs[1]])
        self.assertEqual(state["preLaunchConfirmStatusReused"],1)
        self.assertEqual(state["preLaunchConfirmStatusBatches"],1)

    async def test_malformed_signature_never_poison_batch(self):
        rpc=AsyncMock(return_value={"value":[None]})
        ns=extract_helpers("pre_launch_shredstream.py",{"_pre_launch_batch_statuses"},{"_solana_rpc_call":rpc})
        await ns["_pre_launch_batch_statuses"]([{"creation_signature":"bad"},{"creation_signature":SIG}],{})
        rpc.assert_awaited_once_with("getSignatureStatuses",[[SIG],{"searchTransactionHistory":True}])


class MigrationTests(unittest.TestCase):
    def test_early_gate_keeps_canonical_prepare_unmodified(self):
        self.assertIn("s.independent_buyers_5s >= 3 AND s.independent_buy_sol_3s >= 1",SQL)
        self.assertIn("interval '3 seconds'",SQL)
        self.assertIn("interval '5 seconds'",SQL)
        self.assertIn("t.trader IS DISTINCT FROM p_creator",SQL)
        self.assertNotIn("CREATE OR REPLACE FUNCTION public.sniper_live_pre_launch_order_prepare",SQL)
        self.assertIn("u.live_confirmed_at IS NOT NULL",SQL)
        self.assertIn("r.user_rank <= r.free_slots",SQL)
        self.assertIn("'prepared','broadcasting','submitted','unknown'",SQL)
        self.assertIn("'pumpdev','pumpportal','shrine'",SQL)
        self.assertIn("REVOKE ALL ON FUNCTION public.sniper_pre_launch_admission() FROM PUBLIC,anon,authenticated;",SQL)
        self.assertNotIn("UPDATE sniper.pre_launch_create_events e\n  SET status = 'rejected'",SQL)

    def test_limits_and_storage_guard(self):
        self.assertIn("p_limit, 8), 8",SQL)
        self.assertIn("p_limit,4),4",SQL)
        self.assertIn("LIMIT 64",SQL)
        src=(RUNTIME/"api_server.py").read_text()
        self.assertIn('"rpc/sniper_pre_launch_create_pending"',src)
        self.assertIn('"rpc/sniper_pre_launch_create_confirm"',src)



class FastHandoffRegressionTests(unittest.TestCase):
    def test_prelaunch_worker_does_not_sleep_before_consuming_wakeup(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        empty_branch=worker[worker.index("if not isinstance(targets, list) or not targets:"):worker.index("wake = state.get(\"_preLaunchReadyWakeEvent\")",worker.index("if not isinstance(targets, list) or not targets:"))]
        self.assertNotIn("await sleep(0.5)",empty_branch)
        self.assertIn("await _wait_ready(2.5)",worker)
        self.assertIn("asyncio.wait_for(wake.wait(), timeout=timeout)",worker)

    def test_prelaunch_ready_target_poll_uses_buy_top_priority(self):
        source = (RUNTIME / "sniper_live_engine.py").read_text(encoding="utf-8")
        start = source.index("async def pre_launch_entry_worker")
        end = source.index("def _effective_stop_loss_trigger_pct", start)
        worker = source[start:end]
        marker = '"rpc/sniper_pre_launch_ready_targets"'
        position = worker.index(marker)
        context_position = worker.rfind('async with priority_context("buy_top")', 0, position)
        self.assertGreater(context_position, 0)
        self.assertLess(position - context_position, 300)

    def test_transient_preflight_failures_get_one_fresh_claim_retry(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        self.assertIn("_pre_launch_retry_claim_once(",source)
        self.assertIn('action="release"',source)
        self.assertIn("preLaunchPreflightRetryReleased",source)
        self.assertIn('"preflight_timeout", "preflight_deadline_exceeded"',worker)
        self.assertNotIn("retrying same idempotency key",worker)
        self.assertIn("rpc/sniper_pre_launch_retry_release",worker)

    def test_prelaunch_worker_wakes_on_new_ready_create_without_poll_delay(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        self.assertIn("await _wait_ready(0.5)",worker)
        self.assertIn("event.set()",worker)

    def test_prelaunch_order_handoff_uses_buy_top_priority(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        self.assertGreaterEqual(worker.count('async with priority_context("buy")'),4)
        submit_pos = worker.index("result = await submit_live_order(")
        context_pos = worker.rfind('async with priority_context("buy_top")', 0, submit_pos)
        self.assertGreater(context_pos, 0)
        self.assertLess(submit_pos - context_pos, 200)
        priority=(RUNTIME/"supabase_priority.py").read_text()
        self.assertIn('"emergency_sell": 0, "sell": 1',priority)
        self.assertIn('"buy": 3, "buy_low": 4, "background": 5',priority)

    def test_prelaunch_preflight_reports_each_stage_and_exact_timeout_stage(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        for stage in ("profitability_capacity", "mayhem_check", "creator_holder_check",
                      "vertical_reversal_guard", "curve_low_price_gate"):
            self.assertIn(f'"{stage}"',worker)
        self.assertIn('"stage_timings_ms"',worker)
        self.assertIn('"cancelled_stages"',worker)
        self.assertIn('preflight timeout mint=%s stage=%s',worker)
        self.assertIn('preflight stages mint=%s outcome=%s total_ms=%.1f stages_ms=%s',worker)

    def test_three_second_delay_reuses_valid_chain_proofs_instead_of_repeating_checks(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        self.assertIn("pre_launch_verified_proofs_get(",worker)
        self.assertIn("pre_launch_verified_proofs_put(",worker)
        self.assertIn("PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS",worker)
        self.assertNotIn("time.monotonic()-proof_started >= 3.0",worker)
        self.assertIn('stage_trace["proof_cache_reused"] = True',worker)
        # The volatile DB market gates are still called on every preflight pass.
        self.assertIn('"vertical_reversal_guard"',worker)
        self.assertIn('"curve_low_price_gate"',worker)

    def test_prelaunch_chain_guards_are_parallel_and_fail_closed(self):
        source=(RUNTIME/"sniper_live_engine.py").read_text()
        start=source.index("async def pre_launch_entry_worker")
        end=source.index("\ndef _effective_stop_loss_trigger_pct",start)
        worker=source[start:end]
        self.assertIn("mayhem_result, holder_result = await asyncio.gather(",worker)
        self.assertIn("mayhem_task, holder_task, return_exceptions=True",worker)
        self.assertIn("preLaunchMayhemUnverified",worker)
        self.assertIn("preLaunchCreatorHolderUnverified",worker)
        self.assertIn("creator_is_holder = holder_result",worker)

    def test_prelaunch_wallet_lookup_overlaps_attribution_but_not_balance_or_secret(self):
        source=(RUNTIME/"sniper_live_lifecycle.py").read_text()
        start=source.index("async def submit_live_order")
        submit=source[start:]
        task=submit.index("prelaunch_wallet_task =")
        attribution=submit.index("rpc/sniper_live_order_set_source_attribution")
        wallet_await=submit.index("await prelaunch_wallet_task")
        balance=submit.index("balance_checker(str(wallet[\"publicKey\"]))")
        secret=submit.index("rpc/sniper_live_order_wallet_secret")
        broadcast=submit.index('await _transition(supabase_request, order_id, "broadcasting")')
        self.assertLess(task,attribution)
        self.assertLess(attribution,wallet_await)
        self.assertLess(wallet_await,balance)
        self.assertLess(balance,secret)
        self.assertLess(secret,broadcast)


class ShrineExecutionRouteMigrationTests(unittest.TestCase):
    def test_shrine_route_is_limited_to_external_prelaunch_sources(self):
        migration = (
            ROOT / "supabase/migrations/20261230130000_allow_shrine_prelaunch_execution_route.sql"
        ).read_text()
        self.assertIn("'shrine'", migration)
        self.assertIn("source_attribution->>'strategy' = 'pre_launch_entry'", migration)
        self.assertIn("IN ('BONK','STONKFUN','METEORA_DBC')", migration)
        self.assertIn("status = 'broadcasting'", migration)
        self.assertIn("GRANT EXECUTE", migration)


class PumpDataPrimarySourceTests(unittest.TestCase):
    def test_pumpdata_is_primary_and_shredstream_credentials_cannot_override_it(self):
        source=(RUNTIME/"pre_launch_shredstream.py").read_text()
        start=source.index("async def pre_launch_shredstream_worker")
        worker=source[start:]
        self.assertIn('await _pumpdata_create_feed(\n                        _enqueue_create if callable(on_create) else None, state, seen,\n                    )',worker)
        self.assertIn('state["preLaunchShredProvider"] = "pumpdata"',worker)
        self.assertNotIn('os.getenv("PUMP_SHREDSTREAM_ENDPOINT"',worker)
        self.assertNotIn('os.getenv("PUMP_SHREDSTREAM_TOKEN"',worker)
        self.assertNotIn('_stream_thread(',worker)


class ConfirmationThroughputTests(unittest.TestCase):
    def test_confirmation_batch_validates_rows_concurrently_without_weakening_stale_gate(self):
        source=(RUNTIME/"pre_launch_shredstream.py").read_text()
        start=source.index("async def pre_launch_confirmation_worker")
        end=source.index("\n\nasync def pre_launch_shredstream_worker",start)
        worker=source[start:end]
        self.assertIn("asyncio.gather(",worker)
        self.assertIn("_pre_launch_confirm_evidence(",worker)
        self.assertIn('payload={"p_limit": 8}',worker)
        self.assertNotIn("time.monotonic() - started >= 4.0",worker)
        migration=(ROOT/"supabase/migrations/20261225005000_pre_launch_reject_stale_at_ingest.sql").read_text().lower()
        self.assertIn("when e.received_at >= clock_timestamp() - interval '15 seconds' then p_status",migration)
        self.assertIn("else 'rejected'",migration)
        self.assertIn("then 'stale_over_15s'",migration)



class ConfirmationReasonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.transaction = {
            "slot": 7,
            "meta": {"err": None, "loadedAddresses": {}},
            "transaction": {"message": {"accountKeys": [MINT]}},
        }
        self.status = {"slot": 7, "confirmationStatus": "confirmed", "err": None}
        self.curve = {
            "address": "curve",
            "complete": False,
            "real_token_reserves": 100,
            "real_quote_reserves": 200,
            "is_mayhem_mode": False,
        }

    def helpers(self, transaction=None, curve=None):
        ns = extract_helpers(
            "pre_launch_shredstream.py",
            {"_pre_launch_curve_readiness_reason", "pump_curve_execution_ready",
             "_pre_launch_confirm_evidence"},
            {
                "Any": object,
                "SHRINE_LAUNCHPAD_CREATE_PROGRAMS": {},
                "fetch_confirmed_transaction": AsyncMock(return_value=transaction),
                "_get_pump_curve_state": AsyncMock(return_value=curve),
            },
        )
        return ns

    def row(self):
        return {
            "mint": MINT,
            "creation_signature": SIG,
            "creation_slot": 7,
            "bonding_curve": "curve",
        }

    async def test_signature_stage_inconclusive_reasons_are_distinct(self):
        ns = self.helpers(self.transaction, self.curve)
        check = ns["_pre_launch_confirm_evidence"]
        self.assertEqual((await check(self.row(), None))["reason"], "signature_status_unavailable")
        pending = {**self.status, "confirmationStatus": "processed"}
        self.assertEqual((await check(self.row(), pending))["reason"], "signature_not_confirmed")
        wrong_slot = {**self.status, "slot": 8}
        self.assertEqual((await check(self.row(), wrong_slot))["reason"], "signature_slot_mismatch")

    async def test_transaction_stage_distinguishes_unavailable_and_slot_mismatch(self):
        ns = self.helpers(None, self.curve)
        result = await ns["_pre_launch_confirm_evidence"](self.row(), self.status)
        self.assertEqual(result["reason"], "transaction_unavailable")
        self.assertIn("transaction", result["stage_ms"])

        ns = self.helpers({**self.transaction, "slot": 8}, self.curve)
        result = await ns["_pre_launch_confirm_evidence"](self.row(), self.status)
        self.assertEqual(result["reason"], "transaction_slot_mismatch")

    async def test_curve_stage_reports_exact_readiness_failure(self):
        cases = [
            (None, "curve_account_unavailable"),
            ({"complete": False}, "curve_address_missing"),
            ({**self.curve, "address": "other"}, "curve_address_mismatch"),
            ({**self.curve, "complete": True}, "curve_not_open"),
            ({**self.curve, "real_token_reserves": 0}, "curve_token_reserves_empty"),
            ({**self.curve, "real_quote_reserves": 0}, "curve_sol_reserves_empty"),
        ]
        for curve, reason in cases:
            with self.subTest(reason=reason):
                ns = self.helpers(self.transaction, curve)
                result = await ns["_pre_launch_confirm_evidence"](self.row(), self.status)
                self.assertEqual(result["reason"], reason)
                self.assertIn("transaction", result["stage_ms"])
                self.assertIn("curve", result["stage_ms"])

    async def test_verified_shrine_launchpad_create_uses_pool_owner_proof(self):
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        transaction = {
            "slot": 7,
            "meta": {"err": None, "loadedAddresses": {}},
            "transaction": {"message": {"accountKeys": [MINT, pool, "LaunchLabProgram"]}},
        }
        pool_check = AsyncMock(return_value={"address": pool, "owner": "LaunchLabProgram", "data_len": 256})
        ns = extract_helpers(
            "pre_launch_shredstream.py",
            {"_pre_launch_curve_readiness_reason", "pump_curve_execution_ready",
             "_pre_launch_confirm_evidence"},
            {
                "Any": object,
                "SHRINE_LAUNCHPAD_CREATE_PROGRAMS": {"BONK": "LaunchLabProgram"},
                "SHRINE_SOL_QUOTE_MINTS": {"So11111111111111111111111111111111111111112"},
                "fetch_confirmed_transaction": AsyncMock(return_value=transaction),
                "_get_pump_curve_state": AsyncMock(),
                "_get_shrine_launchpad_pool_state": pool_check,
            },
        )
        row = {
            **self.row(), "bonding_curve": pool,
            "attribution": {
                "launch_protocol": "BONK",
                "quote_mint": "So11111111111111111111111111111111111111112",
            },
        }
        result = await ns["_pre_launch_confirm_evidence"](row, self.status)
        self.assertEqual(result["kind"], "curve_ready")
        self.assertEqual(result["launch_protocol"], "BONK")
        pool_check.assert_awaited_once_with(pool, "BONK")

    async def test_shrine_launchpad_pool_missing_from_create_transaction_fails_closed(self):
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        pool_check = AsyncMock(return_value={"address": pool, "owner": "LaunchLabProgram", "data_len": 256})
        ns = extract_helpers(
            "pre_launch_shredstream.py",
            {"_pre_launch_curve_readiness_reason", "pump_curve_execution_ready",
             "_pre_launch_confirm_evidence"},
            {
                "Any": object,
                "SHRINE_LAUNCHPAD_CREATE_PROGRAMS": {"BONK": "LaunchLabProgram"},
                "SHRINE_SOL_QUOTE_MINTS": {"So11111111111111111111111111111111111111112"},
                "fetch_confirmed_transaction": AsyncMock(return_value={
                    "slot": 7,
                    "meta": {"err": None, "loadedAddresses": {}},
                    "transaction": {"message": {"accountKeys": [MINT, "LaunchLabProgram"]}},
                }),
                "_get_pump_curve_state": AsyncMock(),
                "_get_shrine_launchpad_pool_state": pool_check,
            },
        )
        row = {
            **self.row(), "bonding_curve": pool,
            "attribution": {
                "launch_protocol": "BONK",
                "quote_mint": "So11111111111111111111111111111111111111112",
            },
        }
        result = await ns["_pre_launch_confirm_evidence"](row, self.status)
        self.assertEqual(result["kind"], "rejected")
        self.assertEqual(result["error"], "confirmed_transaction_missing_launchpad_pool")
        pool_check.assert_not_awaited()

    async def test_valid_chain_and_curve_evidence_remains_curve_ready(self):
        ns = self.helpers(self.transaction, self.curve)
        result = await ns["_pre_launch_confirm_evidence"](self.row(), self.status)
        self.assertEqual(result["kind"], "curve_ready")
        self.assertEqual(result["confirmation_slot"], 7)
        self.assertEqual(result["stage_ms"].keys(), {"transaction", "curve"})

    def test_curve_diagnostic_helper_preserves_fail_closed_predicate(self):
        ns = self.helpers(self.transaction, self.curve)
        ready = ns["pump_curve_execution_ready"]
        reason = ns["_pre_launch_curve_readiness_reason"]
        self.assertTrue(ready(self.curve, "curve"))
        self.assertIsNone(reason(self.curve, "curve"))
        self.assertFalse(ready({**self.curve, "complete": True}, "curve"))
        self.assertEqual(reason({**self.curve, "complete": True}, "curve"), "curve_not_open")


class FreshnessOnlyObservationModeTests(unittest.TestCase):
    def test_temporary_mode_keeps_only_create_freshness_before_buy_handoff(self):
        source = (RUNTIME/"sniper_live_engine.py").read_text()
        self.assertRegex(source, r"PRE_LAUNCH_FRESHNESS_ONLY_MODE\s*=\s*True")
        self.assertIn("if not PRE_LAUNCH_FRESHNESS_ONLY_MODE:", source)
        self.assertIn('{"method": "freshness_only_observation"}', source)
        self.assertIn("PRE_LAUNCH_WINDOW_MS", source)
        # Market/creator guards remain in the reversible disabled branch, not the active path.
        self.assertIn("sniper_pre_launch_vertical_reversal_guard", source)
        self.assertIn("sniper_pre_launch_entry_price_gate", source)
        self.assertIn("creator_not_top20_holder", source)


class EntryPipelineTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the actual worker with fake network and no signed transactions."""

    async def _run_worker(self, targets, submit, *, admission=None, enabled=True):
        import json
        import math
        import re
        import sys
        import types
        import uuid
        from datetime import datetime, timezone
        from contextlib import asynccontextmanager
        from unittest.mock import patch

        @asynccontextmanager
        async def priority_context(_):
            yield

        execution = types.ModuleType("sniper_execution")
        execution.LiveExecutionDisabled = type("LiveExecutionDisabled", (RuntimeError,), {})
        execution.live_buy_enabled = execution.live_execution_ready = execution.live_execution_enabled = lambda: True
        priority = types.ModuleType("supabase_priority")
        priority.priority_context = priority_context
        diagnostics = AsyncMock(return_value=True)
        retry = AsyncMock(return_value=True)
        claims = list(targets)
        limits = []
        state = {"_preLaunchReadyWakeEvent": asyncio.Event()}

        async def rpc(method, path, payload):
            self.assertEqual(path, "rpc/sniper_pre_launch_ready_targets")
            limit = payload["p_limit"]
            limits.append(limit)
            self.assertIn(limit, (1, 2))
            result = claims[:limit]
            del claims[:limit]
            return result

        async def settings():
            return {"pre_launch_entry": {"enabled": enabled}}

        ns = extract_helpers("sniper_live_engine.py",
            {"pre_launch_entry_worker", "_pre_launch_timed_stage", "_safe_pre_launch_exception_message"},
            dict(json=json, math=math, re=re, uuid=uuid, datetime=datetime, timezone=timezone,
                 PRE_LAUNCH_WINDOW_MS=30000, PRE_LAUNCH_CHAIN_PROOF_TTL_SECONDS=10,
                 build_live_candidate_attribution=lambda attribution, **kw: dict(attribution),
                 _pre_launch_claim_diagnostic=diagnostics, _pre_launch_retry_claim_once=retry,
                 _schedule_live_profitability_refresh=lambda _: None,
                 submit_live_order=submit))
        # Keep real time and actual asyncio scheduling; the network modules are stubs.
        context = patch.dict(sys.modules, {"sniper_execution": execution, "supabase_priority": priority})
        context.start()
        self.addCleanup(context.stop)
        task = asyncio.create_task(ns["pre_launch_entry_worker"](
            rpc, state, settings, admission=admission))
        self.addAsyncCleanup(self._cancel, task)
        return state, diagnostics, retry, limits

    @staticmethod
    async def _cancel(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    @staticmethod
    def row(i, user):
        return dict(create_id=i, telegram_id=user, mint=str(i)*32,
                    creation_signature=str(i)*88, creation_slot=i,
                    max_trade_sol=0.002,
                    attribution={"pre_launch_received_at_ms": int(time.time()*1000)})

    async def _until(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    async def test_other_wallet_can_finish_and_refill_while_first_is_waiting(self):
        first = asyncio.Event()
        calls = []
        async def submit(**kw):
            calls.append(kw["telegram_id"])
            if kw["telegram_id"] == 1:
                await first.wait()
            return {"orderId": str(kw["telegram_id"]), "status": "confirmed"}
        state, diagnostics, _, limits = await self._run_worker(
            [self.row(1,1), self.row(2,2), self.row(3,3)], submit)
        await self._until(lambda: 3 in calls)
        self.assertEqual(calls, [1,2,3])
        self.assertIn(1,limits)
        self.assertLessEqual(state["preLaunchEntryInFlight"],2)
        first.set()
        await self._until(lambda: diagnostics.await_count == 3)

    async def test_same_wallet_preserves_two_guarded_buy_lanes(self):
        release = asyncio.Event()
        calls = []
        async def submit(**kw):
            calls.append(kw["mint"])
            await release.wait()
            return {"orderId": kw["mint"], "status": "confirmed"}
        state, diagnostics, _, _ = await self._run_worker(
            [self.row(1,1), self.row(2,1)], submit)
        await self._until(lambda: len(calls) == 2)
        self.assertEqual(state["preLaunchEntryInFlight"],2)
        release.set()
        await self._until(lambda: diagnostics.await_count == 2)
        self.assertEqual(state["preLaunchEntryConfirmedTotal"],2)

    async def test_admission_loss_resolves_each_claim_without_buy(self):
        checks = 0
        async def admission():
            nonlocal checks
            checks += 1
            return checks == 1
        submit = AsyncMock()
        _, _, retry, _ = await self._run_worker(
            [self.row(1,1),self.row(2,2)], submit, admission=admission)
        await self._until(lambda: retry.await_count == 2)
        submit.assert_not_awaited()
        self.assertEqual({call.args[2]["create_id"] for call in retry.await_args_list},{1,2})

    async def test_ambiguous_handoff_is_not_released_or_retried(self):
        submit = AsyncMock(side_effect=TimeoutError("ambiguous"))
        _, diagnostics, retry, _ = await self._run_worker([self.row(1,1)],submit)
        await self._until(lambda: diagnostics.await_count == 1)
        submit.assert_awaited_once()
        retry.assert_not_awaited()
        self.assertEqual(diagnostics.await_args.args[2:4],("handoff_error","submit_live_order_exception"))
        self.assertNotIn("action",diagnostics.await_args.kwargs)

    async def test_disabled_worker_claims_nothing(self):
        submit = AsyncMock()
        state, _, _, limits = await self._run_worker([self.row(1,1)],submit,enabled=False)
        await self._until(lambda: state.get("preLaunchEntryWorkerStatus") == "disabled")
        self.assertEqual(limits,[])
        submit.assert_not_awaited()


if __name__=="__main__":
    unittest.main()
