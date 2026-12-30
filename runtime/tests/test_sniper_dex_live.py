import os
from pathlib import Path
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime,timezone
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.hash import Hash
from solders.message import MessageV0
from solders.transaction import VersionedTransaction
import base64
from sniper_execution import (
    SOL_MINT, SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, LiveExecutionError, LiveExecutionDisabled,
    _validate_dex_mint_account,
    _dex_exact_sol_lamports, _validate_dex_exact_in_quote, _validate_dex_buy_economics,
    _get_dex_mint_decimals, _validate_dex_buy_quote_with_retry, execute_jupiter_local_trade,
)
from sniper_live_engine import process_live_entry_candidates
from sniper_live_lifecycle import submit_live_order
from sniper_launch_feed import _dexscreener_pair_activity

MINT="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
def buy_quote():
    return {"inputMint":SOL_MINT,"outputMint":MINT,"inAmount":"20000000","outAmount":"2000000000",
            "otherAmountThreshold":"1940000000","swapMode":"ExactIn","slippageBps":300,
            "priceImpact":-0.4,"routePlan":[{"swapInfo":{"label":"Raydium"}}],
            "signatureFeeLamports":5000,"prioritizationFeeLamports":1000,"rentFeeLamports":2039280}

class SourceAwareMuxSqlTests(unittest.TestCase):
    def test_position_trigger_copies_attribution_only_from_same_wallet_buy(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase/migrations/20261221150000_sniper_end_to_end_source_attribution.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("AND o.telegram_id = NEW.telegram_id", migration)
        self.assertIn("AND o.wallet_id = NEW.wallet_id", migration)
        self.assertIn("AND o.side = 'buy'", migration)

    def test_boost_listing_wins_overlap_then_dex_then_pump(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase/migrations/20261221151000_sniper_live_source_aware_candidate_mux.sql"
        ).read_text(encoding="utf-8")

        self.assertIn("FROM boost_listing b", migration)
        self.assertIn("FROM dex d", migration)
        self.assertIn("FROM pump p", migration)
        self.assertIn("WHERE NOT EXISTS (\n    SELECT 1 FROM boost_listing b\n    WHERE b.telegram_id=d.telegram_id AND b.mint=d.mint\n  )", migration)
        self.assertIn("SELECT 1 FROM dex d\n      WHERE d.telegram_id=p.telegram_id AND d.mint=p.mint", migration)
        self.assertIn("3 AS route_priority", migration)
        self.assertIn("2 AS route_priority", migration)
        self.assertIn("1 AS route_priority", migration)
        self.assertIn("ORDER BY m.route_priority DESC,m.ordinality,m.mint", migration)
        self.assertIn("AND ll.event_at=m.launch_at", migration)
        self.assertIn("raw.detail ->> 'source_message_at'", migration)
        self.assertIn("raw.detail ->> 'observed_at'", migration)
        self.assertIn("<= m.entry_at", migration)
        self.assertIn("jsonb_object_agg(k.source_key", migration)
        self.assertIn("pg_catalog.pg_input_is_valid", migration)
        self.assertIn("t.source <> 'legacy_unattributed'", migration)

    def test_boost_listing_reentry_uses_latest_position_result(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase/migrations/20261222001500_sniper_boost_listing_latest_position_loss_gate.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("p.status IN ('buy_pending','open','sell_pending','parked')", migration)
        self.assertIn("p.status='closed' AND p.net_pnl_sol < 0", migration)
        self.assertIn("interval '5 minutes'", migration)
        self.assertIn("coalesce(p.closed_at,p.updated_at,p.opened_at,p.created_at)", migration)
        self.assertIn("newer.telegram_id=p.telegram_id AND newer.mint=p.mint", migration)
        self.assertIn("coalesce(newer.closed_at,newer.updated_at,newer.opened_at,newer.created_at)", migration)
        self.assertIn("o.status IN ('prepared','broadcasting','submitted','unknown')", migration)
        self.assertIn("o.status='confirmed' AND NOT EXISTS", migration)
        self.assertNotIn("FROM sniper.live_orders_archive", migration)
        self.assertIn("c.last_seen_at BETWEEN pg_catalog.now() - interval '180 seconds'", migration)
        self.assertIn("AND s.max_trade_sol > 0 AND s.max_trade_sol <= opt.max_lot_sol", migration)
        self.assertIn("AND (NOT s.exclude_mayhem OR c.is_mayhem IS NOT TRUE)", migration)

    def test_attribution_rpc_only_updates_prepared_buy_orders(self):
        migration = (
            Path(__file__).resolve().parents[1]
            / "supabase/migrations/20261221150000_sniper_end_to_end_source_attribution.sql"
        ).read_text(encoding="utf-8")
        self.assertIn("v_side <> 'buy'", migration)
        self.assertIn("AND status = 'prepared' AND side = 'buy'", migration)


class DexQuoteTests(unittest.TestCase):
    def test_exact_lot(self):
        self.assertEqual(_dex_exact_sol_lamports(0.02),"20000000")
        with self.assertRaises(LiveExecutionError):
            _dex_exact_sol_lamports("0.0000000001")

    def test_mismatch_and_quote_threshold_fail_closed(self):
        for change in ({"inAmount":"20000001"},{"outputMint":SOL_MINT},{"swapMode":"ExactOut"},
                       {"otherAmountThreshold":"1700000000"},{"slippageBps":301},{"routePlan":[]}):
            q=buy_quote();q.update(change)
            with self.subTest(change=change),self.assertRaises(LiveExecutionError):
                _validate_dex_exact_in_quote(q,input_mint=SOL_MINT,output_mint=MINT,amount_raw="20000000",max_slippage_bps=300)

    def test_price_impact_is_reported_but_not_double_gated(self):
        for impact in ("-5","4.5","0"):
            q=buy_quote();q["priceImpact"]=impact
            self.assertEqual(_validate_dex_exact_in_quote(
                q,input_mint=SOL_MINT,output_mint=MINT,amount_raw="20000000",max_slippage_bps=300
            ),(2000000000,1940000000))

    def test_drift_and_fee_guard(self):
        q=buy_quote()
        kwargs=dict(mint=MINT,amount=0.02,decimals=6,max_slippage_bps=300,public_key="wallet")
        self.assertEqual(_validate_dex_buy_economics(q,entry_reference_price_sol=Decimal("0.00001"),**kwargs),1940000000)
        with self.assertRaises(LiveExecutionError):
            _validate_dex_buy_economics(q,entry_reference_price_sol=Decimal("0.000005"),**kwargs)
        q["rentFeeLamports"]=10000000
        with self.assertRaises(LiveExecutionError):
            _validate_dex_buy_economics(q,entry_reference_price_sol=Decimal("0.00001"),**kwargs)

    def test_dex_discovery_can_find_larger_move_without_relaxing_default(self):
        pair={"chainId":"solana","dexId":"raydium","pairAddress":str(Keypair().pubkey()),
              "baseToken":{"address":MINT,"name":"test","symbol":"T"},"quoteToken":{"address":SOL_MINT,"symbol":"SOL"},
              "liquidity":{"usd":10000},"volume":{"h1":10000},"txns":{"m5":{"buys":20,"sells":5}},"priceChange":{"m5":25}}
        self.assertIsNone(_dexscreener_pair_activity(pair))
        result=_dexscreener_pair_activity(pair,max_move_pct=40.0)
        self.assertEqual(result["dexId"],"raydium")
        self.assertEqual(result["quoteMint"],SOL_MINT)

class DexAsyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.vertical_guard_patch = patch("sniper_live_engine._live_vertical_reversal_guard", new=AsyncMock(return_value="allow"))
        self.vertical_guard_patch.start()
        self.addCleanup(self.vertical_guard_patch.stop)

    async def test_quote_quality_rejection_gets_one_fresh_quote(self):
        fresh=buy_quote()
        get_order=AsyncMock(return_value=fresh)
        with patch("sniper_execution._jupiter_get_order",new=get_order), \
             patch("sniper_execution._validate_dex_buy_economics",side_effect=[
                 LiveExecutionError("jupiter_dex_quote_quality_rejected"),1940000000
             ]) as validate:
            order,minimum,quoted_at=await _validate_dex_buy_quote_with_retry(
                buy_quote(),public_key="wallet",mint=MINT,amount=.02,decimals=6,
                max_slippage_bps=300,priority_fee_sol=None,entry_reference_price_sol="0.00001",
            )
        self.assertIs(order,fresh)
        self.assertEqual(minimum,1940000000)
        self.assertIsInstance(quoted_at,float)
        get_order.assert_awaited_once()
        self.assertEqual(get_order.call_args.kwargs["max_slippage_bps"],300)
        self.assertEqual(get_order.call_args.kwargs["side"],"buy")
        self.assertEqual(validate.call_count,2)

    async def test_second_quote_quality_rejection_fails_closed(self):
        get_order=AsyncMock(return_value=buy_quote())
        with patch("sniper_execution._jupiter_get_order",new=get_order), \
             patch("sniper_execution._validate_dex_buy_economics",side_effect=LiveExecutionError(
                 "jupiter_dex_quote_quality_rejected")) as validate:
            with self.assertRaisesRegex(LiveExecutionError,"jupiter_dex_quote_quality_rejected"):
                await _validate_dex_buy_quote_with_retry(
                    buy_quote(),public_key="wallet",mint=MINT,amount=.02,decimals=6,
                    max_slippage_bps=300,priority_fee_sol=None,entry_reference_price_sol="0.00001",
                )
        get_order.assert_awaited_once()
        self.assertEqual(validate.call_count,2)

    async def test_mint_safety_rejection_does_not_retry_quote(self):
        get_order=AsyncMock()
        with patch("sniper_execution._jupiter_get_order",new=get_order), \
             patch("sniper_execution._validate_dex_buy_economics",side_effect=LiveExecutionDisabled(
                 "dex_mint_safety_unverified")) as validate:
            with self.assertRaisesRegex(LiveExecutionDisabled,"dex_mint_safety_unverified"):
                await _validate_dex_buy_quote_with_retry(
                    buy_quote(),public_key="wallet",mint=MINT,amount=.02,decimals=6,
                    max_slippage_bps=300,priority_fee_sol=None,entry_reference_price_sol="0.00001",
                )
        get_order.assert_not_awaited()
        validate.assert_called_once()

    async def test_mint_authority_gate(self):
        raw = bytearray(82)
        raw[44:46] = bytes([6,1])
        def account(owner, data):
            return {"owner":owner, "data":[base64.b64encode(data).decode(),"base64"]}
        payload = {"value":account(SPL_TOKEN_PROGRAM_ID,raw)}
        with patch("sniper_execution._solana_rpc_call",new=AsyncMock(return_value=payload)) as rpc:
            self.assertEqual(await _get_dex_mint_decimals(MINT),6)
            self.assertEqual(rpc.call_args.args[1][1]["encoding"],"base64")
            for i in (0,46):
                bad = bytearray(raw);bad[i] = 1
                payload["value"] = account(SPL_TOKEN_PROGRAM_ID,bad)
                with self.assertRaisesRegex(LiveExecutionDisabled,"dex_mint_authority_active"):
                    await _get_dex_mint_decimals(MINT)

    async def test_token_2022_metadata_only(self):
        raw = bytearray(166);raw[44:46] = bytes([6,1]);raw[165] = 1
        def tlv(ext, data):
            return ext.to_bytes(2,"little")+len(data).to_bytes(2,"little")+data
        def account(data, owner=TOKEN_2022_PROGRAM_ID):
            return {"owner":owner,"data":[base64.b64encode(data).decode(),"base64"]}
        pointer = tlv(18,bytes(64))
        metadata = tlv(19,bytes(32)+bytes(Pubkey.from_string(MINT))+bytes(16))
        valid = raw+pointer+metadata
        self.assertEqual(_validate_dex_mint_account(MINT,account(raw[:82])),6)
        self.assertEqual(_validate_dex_mint_account(MINT,account(valid)),6)
        for ext in (1,4,9,12,14,65535):
            with self.subTest(ext=ext),self.assertRaisesRegex(LiveExecutionDisabled,"dex_mint_extension_unsafe"):
                _validate_dex_mint_account(MINT,account(raw+tlv(ext,bytes(64))))
        for bad in (valid[:-1],raw+pointer+pointer,raw+tlv(18,b"bad"),raw+tlv(19,bytes(80)),
                    raw[:165]+bytes([2])+pointer,raw[:82]+bytes([1])+raw[83:]+pointer):
            with self.subTest(bad=bytes(bad).hex()[:40]),self.assertRaisesRegex(LiveExecutionDisabled,"dex_mint_layout_unverified"):
                _validate_dex_mint_account(MINT,account(bad))
        with self.assertRaisesRegex(LiveExecutionDisabled,"dex_mint_layout_unverified"):
            _validate_dex_mint_account(MINT,account(valid,SPL_TOKEN_PROGRAM_ID))

    async def test_reverse_route_uses_expected_buy_output_not_slippage_floor(self):
        key = Keypair()
        quote = buy_quote()
        quote["transaction"] = "mock-unsigned-transaction"
        reverse = AsyncMock()
        with (
            patch.dict(os.environ, {"SNIPER_LIVE_TRADING_ENABLED": "true", "SNIPER_LIVE_BUY_ENABLED": "true"}),
            patch("sniper_execution._get_dex_mint_decimals", new=AsyncMock(return_value=6)),
            patch("sniper_execution._jupiter_get_order", new=AsyncMock(return_value=quote)),
            patch("sniper_execution._simulate_jupiter_order", new=AsyncMock(return_value={"ok": True})),
            patch("sniper_execution._check_dex_reverse_quote", new=reverse),
            patch("sniper_execution._sign_jupiter_transaction", side_effect=LiveExecutionError("stop_before_sign")),
        ):
            with self.assertRaisesRegex(LiveExecutionError, "stop_before_sign"):
                await execute_jupiter_local_trade(
                    public_key=str(key.pubkey()), secret_key_base58=str(key),
                    mint=MINT, side="buy", amount=0.02, max_slippage_bps=300,
                    entry_reference_price_sol="0.00001",
                )
        reverse.assert_awaited_once_with(
            mint=MINT, quoted_tokens_raw=2_000_000_000,
            buy_lamports="20000000", max_slippage_bps=300,
        )

    async def test_buy_aborts_before_signing_on_reverse_quote_failure(self):
        key=Keypair();q=buy_quote()
        with patch.dict(os.environ,{"SNIPER_LIVE_TRADING_ENABLED":"true","SNIPER_LIVE_BUY_ENABLED":"true"}), \
             patch("sniper_execution._get_dex_mint_decimals",new=AsyncMock(return_value=6)), \
             patch("sniper_execution._jupiter_get_order",new=AsyncMock(return_value=q)), \
             patch("sniper_execution._simulate_jupiter_order",new=AsyncMock(return_value={"ok":True})), \
             patch("sniper_execution._check_dex_reverse_quote",new=AsyncMock(side_effect=LiveExecutionError("reverse"))), \
             patch("sniper_execution.LP_GUARD.route_status",return_value="locked"), \
             patch("sniper_execution._sign_jupiter_transaction") as sign:
            with self.assertRaisesRegex(LiveExecutionError,"reverse"):
                await execute_jupiter_local_trade(public_key=str(key.pubkey()),secret_key_base58=str(key),
                    mint=MINT,side="buy",amount=.02,max_slippage_bps=300,entry_reference_price_sol="0.00001")
            sign.assert_not_called()

    async def test_buy_success_uses_verified_quote_and_no_requote(self):
        key=Keypair();q=buy_quote();msg=MessageV0.try_compile(key.pubkey(),[],[],Hash.default())
        tx=VersionedTransaction(msg,[key]);q.update(transaction=base64.b64encode(bytes(tx)).decode(),requestId="test-request")
        with patch.dict(os.environ,{"SNIPER_LIVE_TRADING_ENABLED":"true","SNIPER_LIVE_BUY_ENABLED":"true"}), \
             patch("sniper_execution._get_dex_mint_decimals",new=AsyncMock(return_value=6)), \
             patch("sniper_execution._jupiter_get_order",new=AsyncMock(return_value=q)) as get_order, \
             patch("sniper_execution._simulate_jupiter_order",new=AsyncMock(return_value={"ok":True})), \
             patch("sniper_execution._guard_jupiter_buy_cost",new=AsyncMock()) as cost_guard, \
             patch("sniper_execution._check_dex_reverse_quote",new=AsyncMock()) as reverse, \
             patch("sniper_execution.LP_GUARD.route_status",return_value="locked"), \
             patch("sniper_execution._jupiter_api_key",return_value="test"), \
             patch("sniper_execution.ClientSession") as factory:
            session=factory.return_value.__aenter__.return_value
            session.post=MagicMock()
            response=session.post.return_value.__aenter__.return_value
            response.status=200
            response.json=AsyncMock(return_value={"status":"Success","code":0,"signature":str(tx.signatures[0]),"totalInputAmount":"20000000"})
            result=await execute_jupiter_local_trade(public_key=str(key.pubkey()),secret_key_base58=str(key),
                mint=MINT,side="buy",amount=.02,max_slippage_bps=300,entry_reference_price_sol="0.00001")
        self.assertEqual(result["status"],"confirmed")
        get_order.assert_awaited_once()
        self.assertEqual(get_order.call_args.kwargs["side"],"buy")
        reverse.assert_awaited_once()
        cost_guard.assert_awaited_once()
        self.assertEqual(cost_guard.call_args.kwargs["amount"],.02)
        self.assertEqual(reverse.call_args.kwargs["quoted_tokens_raw"],2000000000)

    async def test_unauthorized_dex_buy_never_reaches_pump_or_executor(self):
        import uuid
        async def req(method,path,payload=None):
            if path.endswith("sniper_user_settings_get"):return {"mode":"live","enabled":True,"live_armed":True}
            if path.endswith("sniper_live_dex_entry_allowed_v2"):return False
            raise AssertionError(path)
        with patch.dict(os.environ,{"SNIPER_LIVE_TRADING_ENABLED":"true","SNIPER_LIVE_BUY_ENABLED":"true"}),patch("sniper_live_lifecycle._get_pump_curve_state",new=AsyncMock()) as curve:
            ex=AsyncMock()
            with self.assertRaisesRegex(LiveExecutionDisabled,"dex_entry_not_authorized"):
                await submit_live_order(telegram_id=1,client_order_id=str(uuid.uuid4()),mint=MINT,side="buy",amount=.02,
                    supabase_request=req,pool="jupiter",executor=ex)
            curve.assert_not_awaited();ex.assert_not_awaited()

    async def test_non_curve_lp_check_blocks_before_order_preparation(self):
        import uuid
        for pool in ("jupiter", "boost_listing"):
            for status in ("unlocked",):
                paths = []
                async def req(method, path, payload=None):
                    paths.append(path)
                    if path.endswith("sniper_user_settings_get"):
                        return {"mode":"live", "enabled":True, "live_armed":True}
                    if path.endswith("sniper_live_dex_entry_allowed_v2"):
                        return True
                    raise AssertionError(path)
                ex = AsyncMock()
                with patch.dict(os.environ,{"SNIPER_LIVE_TRADING_ENABLED":"true","SNIPER_LIVE_BUY_ENABLED":"true"}), \
                     patch("sniper_live_lifecycle._get_pump_curve_mayhem_status",new=AsyncMock(return_value=False)), \
                     patch("sniper_live_lifecycle.LP_GUARD.check",return_value=status):
                    expected = "live_lp_unlocked"
                    with self.assertRaisesRegex(LiveExecutionDisabled, expected):
                        await submit_live_order(telegram_id=1,client_order_id=str(uuid.uuid4()),
                            mint=MINT,side="buy",amount=.002,supabase_request=req,pool=pool,executor=ex,
                            boost_legacy_client_order_id=str(uuid.uuid4()) if pool == "boost_listing" else None)
                ex.assert_not_awaited()
                self.assertFalse(any("order_prepare" in path for path in paths))

    async def test_mux_passes_dex_route(self):
        now=datetime.now(timezone.utc).isoformat()
        req=AsyncMock(return_value=[{"telegram_id":1,"mint":MINT,"launch_at":now,"entry_at":now,"max_trade_sol":.02,
                                      "entry_price_sol":"0.00001","execution_route":"jupiter"}])
        submit=AsyncMock(return_value={"status":"confirmed"})
        with patch("sniper_live_engine.LP_GUARD.check",return_value="locked"):
            result=await process_live_entry_candidates(req,submit_order=submit,include_dex=True)
        self.assertEqual(result["confirmed"],1)
        self.assertEqual(submit.call_args.kwargs["pool"],"jupiter")

    async def test_source_aware_and_legacy_mux_failure_preserves_legacy_pump(self):
        req=AsyncMock(side_effect=[
            RuntimeError("source-aware mux not deployed"),
            RuntimeError("legacy mux unavailable"),
            [],
        ])
        result=await process_live_entry_candidates(req,include_dex=True)
        self.assertEqual(result["checked"],0)
        self.assertEqual(
            [call.args[1] for call in req.call_args_list],
            [
                "rpc/sniper_live_entry_candidates_mux_v2",
                "rpc/sniper_live_entry_candidates_mux",
                "rpc/sniper_live_entry_candidates",
            ],
        )

    async def test_slow_dex_lane_does_not_block_shared_sweep_when_ordinary_pump_is_disabled(self):
        import asyncio
        from sniper_live_engine import live_entry_worker
        shared_sweep_seen = asyncio.Event()
        dex_started = asyncio.Event()
        dex_hold = asyncio.Event()
        shared_calls = 0
        now = datetime.now(timezone.utc).isoformat()
        dex_row = {"execution_route":"jupiter", "telegram_id":1, "mint":MINT, "launch_at":now, "entry_at":now, "max_trade_sol":.002}
        pump_row = {"execution_route":"pump", "telegram_id":1, "mint":str(Keypair().pubkey()), "launch_at":now, "entry_at":now, "max_trade_sol":.002}
        async def process(_request, *, include_dex=False, prefetched_rows=None, limit=20, launch_enabled=None, live_state=None):
            nonlocal shared_calls
            if include_dex:
                self.assertEqual(limit, 1)
                self.assertEqual(prefetched_rows, [dex_row])
                dex_started.set()
                await dex_hold.wait()
            else:
                self.assertEqual(prefetched_rows, [])
                shared_calls += 1
                if shared_calls >= 2:
                    shared_sweep_seen.set()
            return {"checked":0,"confirmed":0,"failed":0,"errors":0}
        state = {}
        with patch("sniper_live_engine.live_execution_ready", return_value=True), \\
             patch("sniper_live_engine.live_execution_enabled", return_value=True), \\
             patch("sniper_live_engine.live_buy_enabled", return_value=True), \\
             patch("sniper_live_engine._live_database_missing_checks", new=AsyncMock(return_value=[])), \\
             patch("sniper_live_engine._load_live_entry_candidate_rows", new=AsyncMock(return_value=[
                 dex_row,pump_row])), \\
             patch("sniper_live_engine.LP_GUARD.check", return_value="locked"), \\
             patch("sniper_live_engine.process_live_entry_candidates", side_effect=process):
            request = AsyncMock()
            request.db_available = lambda: True
            task = asyncio.create_task(live_entry_worker(request, state))
            try:
                await asyncio.wait_for(dex_started.wait(), timeout=1)
                await asyncio.wait_for(shared_sweep_seen.wait(), timeout=7)
                self.assertFalse(dex_hold.is_set())
                self.assertTrue(state["dexLiveEntryInFlight"])
                self.assertGreaterEqual(state["ordinaryPumpCandidatesSuppressed"], 2)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_dex_exit_uses_exact_full_take_stop_and_missed_profit_lock(self):
        from sniper_live_engine import _live_price_exit_reason
        row={"execution_route":"jupiter","take_profit_pct":10,"stop_loss_pct":50,"max_slippage_bps":300,
             "peak_net_pnl_pct":40,"trailing_distance_pct":9}
        for pct, expected in [(10,"take_profit"),(25,"take_profit"),(-50,"stop"),(-49,"profit_lock"),(9.99,"profit_lock")]:
            self.assertEqual(_live_price_exit_reason(dict(row,net_pnl_pct=pct),stage=0,staged=True),expected)
        for pct in (-49, 9.99):
            self.assertIsNone(_live_price_exit_reason(dict(row,net_pnl_pct=pct,peak_net_pnl_pct=9.99),stage=0,staged=True))

    async def test_dex_idle_requires_fresh_mark_and_full_idle_from_last_movement(self):
        from datetime import timedelta
        from sniper_live_engine import _dex_idle_exit_due
        now=datetime.now(timezone.utc)
        row={"execution_route":"jupiter","idle_exit_seconds":60,
             "opened_at":(now-timedelta(seconds=120)).isoformat(),
             "last_movement_at":(now-timedelta(seconds=61)).isoformat(),
             "last_mark_at":(now-timedelta(seconds=2)).isoformat()}
        self.assertTrue(_dex_idle_exit_due(row,now))
        self.assertFalse(_dex_idle_exit_due(dict(row,last_movement_at=(now-timedelta(seconds=10)).isoformat()),now))
        self.assertFalse(_dex_idle_exit_due(dict(row,last_mark_at=(now-timedelta(seconds=25)).isoformat()),now))
        self.assertFalse(_dex_idle_exit_due(dict(row,execution_route="pump"),now))
        self.assertFalse(_dex_idle_exit_due(dict(row,idle_exit_seconds=0),now))

    async def test_parallel_dex_tasks_are_bounded_and_distinct(self):
        import asyncio
        from sniper_live_engine import live_entry_worker
        started=set(); held=asyncio.Event(); ready=asyncio.Event()
        now = datetime.now(timezone.utc).isoformat()
        candidates=[{"execution_route":"jupiter","telegram_id":1,"mint":str(Keypair().pubkey()),"launch_at":now,"entry_at":now,"max_trade_sol":.002} for i in range(6)]
        candidates.insert(1,candidates[0])
        async def process(_req,*,include_dex=False,prefetched_rows=None,limit=20,launch_enabled=None,live_state=None):
            if include_dex:
                self.assertEqual(len(prefetched_rows),1)
                mint=prefetched_rows[0]["mint"]
                self.assertNotIn(mint,started)
                started.add(mint)
                if len(started)==3:ready.set()
                await held.wait()
            return {"checked":0,"confirmed":0,"failed":0,"errors":0}
        state={}
        with patch("sniper_live_engine.live_execution_ready",return_value=True), \
             patch("sniper_live_engine.live_execution_enabled",return_value=True), \
             patch("sniper_live_engine.live_buy_enabled",return_value=True), \
             patch("sniper_live_engine._live_database_missing_checks",new=AsyncMock(return_value=[])), \
             patch("sniper_live_engine._load_live_entry_candidate_rows",new=AsyncMock(return_value=candidates)), \
             patch("sniper_live_engine.LP_GUARD.check",return_value="locked"), \
             patch("sniper_live_engine.process_live_entry_candidates",side_effect=process):
            request = AsyncMock()
            request.db_available = lambda: True
            task=asyncio.create_task(live_entry_worker(request,state))
            try:
                await asyncio.wait_for(ready.wait(),1)
                self.assertEqual(started,{row["mint"] for row in candidates[:4]})
                self.assertEqual(state["dexLiveEntryInFlightCount"],3)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
