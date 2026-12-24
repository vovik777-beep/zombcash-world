"""No-network tests of isolation, backpressure, actual CREATE proof and switch."""
import asyncio
import hashlib
import pathlib
import time
import unittest
from unittest.mock import AsyncMock

from pre_launch_entry import PUMP_PROGRAM_ID, confirmed_pump_create_curve
from pre_launch_create_queue import PreLaunchCreateQueue, pre_launch_create_queue_worker

MINT = "A" * 32
CURVE = "B" * 32
SIG = "c" * 88


def b58(raw):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(raw, "big")
    encoded = ""
    while n:
        n, digit = divmod(n, 58)
        encoded = alphabet[digit] + encoded
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + encoded


def transaction(mint=MINT, signature=SIG, kind="create_v2", slot=123):
    return {"slot": slot, "transaction": {"signatures": [signature], "message": {
        "accountKeys": [mint, "authority", CURVE, PUMP_PROGRAM_ID],
        "instructions": [{"programIdIndex": 3, "accounts": [0, 1, 2],
                          "data": b58(hashlib.sha256(("global:" + kind).encode()).digest()[:8])}],
    }}, "meta": {"err": None}}


def curve(mayhem=False):
    return {"address": CURVE, "is_mayhem_mode": mayhem, "complete": False,
            "quote_mint": "11111111111111111111111111111111",
            "real_token_reserves": 100, "virtual_token_reserves": 200,
            "real_quote_reserves": 20, "virtual_quote_reserves": 30}


def launch(mint=MINT, signature=SIG, kind="create"):
    return {"mint": mint, "signature": signature, "eventType": kind}


def state(enabled=True):
    return {"discoverySourceSettings": {"pre_launch_entry": {"enabled": enabled}}}


class CreateProof(unittest.TestCase):
    def test_create_instruction_not_just_account_membership(self):
        self.assertEqual(confirmed_pump_create_curve(transaction(kind="create"), MINT, SIG), CURVE)
        self.assertEqual(confirmed_pump_create_curve(transaction(), MINT, SIG), CURVE)
        self.assertIsNone(confirmed_pump_create_curve(transaction(kind="buy"), MINT, SIG))
        self.assertIsNone(confirmed_pump_create_curve(transaction(), MINT, "wrong"))
        self.assertIsNone(confirmed_pump_create_curve(transaction(), "wrong", SIG))
        tx = transaction()
        tx["meta"]["err"] = {"error": 1}
        self.assertIsNone(confirmed_pump_create_curve(tx, MINT, SIG))

    def test_v0_inner_instruction_loaded_addresses(self):
        tx = transaction()
        msg = tx["transaction"]["message"]
        create = msg["instructions"].pop()
        msg["accountKeys"] = msg["accountKeys"][:2]
        tx["meta"]["loadedAddresses"] = {"writable": [CURVE], "readonly": [PUMP_PROGRAM_ID]}
        tx["meta"]["innerInstructions"] = [{"index": 0, "instructions": [create]}]
        self.assertEqual(confirmed_pump_create_curve(tx, MINT, SIG), CURVE)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, inbox, req, fetch, get_curve):
        task = asyncio.create_task(pre_launch_create_queue_worker(inbox, req, fetch, get_curve))
        self.addAsyncCleanup(self.stop, task)
        return task

    async def stop(self, task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_off_and_non_create_do_not_enqueue_or_call_services(self):
        s = state(False)
        inbox = PreLaunchCreateQueue(s)
        req, fetch, get_curve = (AsyncMock() for _ in range(3))
        await self.start(inbox, req, fetch, get_curve)
        self.assertFalse(inbox.offer(launch(), "pumpdev"))
        self.assertFalse(inbox.offer(launch(), "pumpportal"))
        await asyncio.sleep(0.05)
        self.assertEqual(inbox.queue.qsize(), 0)
        fetch.assert_not_awaited()
        req.assert_not_awaited()
        get_curve.assert_not_awaited()
        s["discoverySourceSettings"]["pre_launch_entry"]["enabled"] = True
        self.assertFalse(inbox.offer(launch(kind="migration"), "pumpportal"))

    async def test_bounded_queue_deduplicates_and_prefers_fresh(self):
        s = state()
        inbox = PreLaunchCreateQueue(s, limit=2)
        self.assertTrue(inbox.offer(launch(), "pumpdev"))
        self.assertFalse(inbox.offer(launch(), "pumpportal"))
        self.assertTrue(inbox.offer(launch(signature="d"*88), "pumpportal"))
        self.assertTrue(inbox.offer(launch(signature="e"*88), "pumpdev"))
        self.assertEqual(inbox.queue.qsize(), 2)
        self.assertEqual(s["preLaunchQueueOverflowDropped"], 1)
        self.assertNotIn((MINT, SIG), inbox.pending)
        self.assertFalse(inbox.offer(launch(signature="f"*88), "pumpdev",
                                     received_ms=int(time.time()*1000)-26_000))
        inbox.clear()
        await asyncio.wait_for(inbox.queue.join(), 0.1)

    async def test_slow_confirmation_does_not_block_market_receiver(self):
        s = state()
        inbox = PreLaunchCreateQueue(s, limit=2)
        started, unblock = asyncio.Event(), asyncio.Event()
        async def fetch(sig, attempts):
            started.set()
            await unblock.wait()
            return transaction(signature=sig)
        req, get_curve = AsyncMock(return_value={"ok": True, "status": "curve_ready"}), AsyncMock(return_value=curve())
        req.db_available = lambda: True
        await self.start(inbox, req, fetch, get_curve)
        self.assertTrue(inbox.offer(launch(), "pumpdev"))
        await asyncio.wait_for(started.wait(), 0.5)
        for i in range(30):
            inbox.offer(launch(signature=("d"*86+str(i).zfill(2))), "pumpportal")
        self.assertLessEqual(inbox.queue.qsize(), 2)
        self.assertGreater(s.get("preLaunchQueueOverflowDropped", 0), 0)
        # Disable during in-flight confirmation; never persist after it completes.
        s["discoverySourceSettings"]["pre_launch_entry"]["enabled"] = False
        unblock.set()
        await asyncio.sleep(0.6)
        req.assert_not_awaited()
        self.assertEqual(inbox.queue.qsize(), 0)

    async def test_confirmed_create_uses_one_atomic_db_write(self):
        inbox = PreLaunchCreateQueue(state())
        fetch = AsyncMock(return_value=transaction())
        get_curve = AsyncMock(return_value=curve())
        req = AsyncMock(return_value={"ok": True, "status": "curve_ready"})
        # AsyncMock dynamically fabricates attributes; real request's db_available is sync.
        req.db_available = lambda: True
        await self.start(inbox, req, fetch, get_curve)
        self.assertTrue(inbox.offer(launch(), "pumpportal"))
        await asyncio.wait_for(inbox.queue.join(), 1)
        fetch.assert_awaited_once_with(SIG, attempts=1)
        get_curve.assert_awaited_once_with(MINT, force_refresh=True)
        req.assert_awaited_once()
        args, kwargs = req.await_args
        self.assertEqual(args, ("POST", "rpc/sniper_pre_launch_create_record_ready"))
        self.assertEqual(kwargs["payload"]["p_event_source"], "pumpportal")
        self.assertEqual(kwargs["payload"]["p_creation_slot"], 123)
        self.assertEqual(kwargs["payload"]["p_bonding_curve"], CURVE)
        self.assertFalse(inbox.offer(launch(), "pumpdev"))

    async def test_mayhem_or_pool_migration_never_reaches_database(self):
        for tx, cv in [(transaction(), curve(True)), (transaction(kind="buy"), curve())]:
            inbox = PreLaunchCreateQueue(state())
            req = AsyncMock(return_value={"ok": True})
            req.db_available = lambda: True
            await self.start(inbox, req, AsyncMock(return_value=tx), AsyncMock(return_value=cv))
            inbox.offer(launch(kind="create_pool"), "pumpdev")
            await asyncio.wait_for(inbox.queue.join(), 1)
            req.assert_not_awaited()
            self.assertEqual(inbox.state["preLaunchQueueRejected"], 1)

    async def test_database_failure_is_isolated_and_next_candidate_succeeds(self):
        inbox = PreLaunchCreateQueue(state())
        async def fetch(sig, attempts):
            return transaction(signature=sig)
        async def write(method, path, payload):
            if payload["p_creation_signature"] == SIG:
                raise RuntimeError("database down")
            return {"ok": True}
        req = AsyncMock(side_effect=write)
        req.db_available = lambda: True
        await self.start(inbox, req, fetch, AsyncMock(return_value=curve()))
        inbox.offer(launch(), "pumpdev")
        inbox.offer(launch(signature="d"*88), "pumpportal")
        await asyncio.wait_for(inbox.queue.join(), 3)
        self.assertEqual(inbox.state["preLaunchQueuePersisted"], 1)
        self.assertEqual(inbox.state["preLaunchQueueErrors"], 3)

    def test_receiver_call_sites_never_await_prelaunch_bridge(self):
        import ast
        path = pathlib.Path(__file__).parents[1] / "sniper_launch_feed.py"
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
                self.assertNotEqual(getattr(node.value.func, "id", ""), "_pre_launch_free_feed_create")
        self.assertTrue(any(isinstance(n, ast.FunctionDef) and n.name == "_pre_launch_free_feed_create"
                            for n in ast.walk(tree)))


if __name__ == "__main__":
    unittest.main()
