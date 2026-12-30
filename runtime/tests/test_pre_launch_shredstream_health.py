import asyncio
import queue
import threading
import types
import unittest
from unittest.mock import patch

import pre_launch_shredstream as shred


class ShrineLaunchpadPoolProofTests(unittest.IsolatedAsyncioTestCase):
    async def test_pool_owner_must_match_launchpad_program(self):
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        expected = shred.SHRINE_LAUNCHPAD_CREATE_PROGRAMS["BONK"]
        response = {"value": {
            "owner": expected, "lamports": 1_000_000,
            "executable": False, "data": ["AAAAAAAAAAA=", "base64"],
        }}
        with patch.object(shred, "_solana_rpc_call", new=__import__("unittest").mock.AsyncMock(return_value=response)):
            state = await shred._get_shrine_launchpad_pool_state(pool, "BONK")
        self.assertEqual(state["address"], pool)
        self.assertEqual(state["owner"], expected)

    async def test_wrong_owner_and_unknown_protocol_fail_closed(self):
        pool = "9EHowJR1dph68EGpHNA8SZbpbVYqD3kx5NLcYVWrCFUy"
        response = {"value": {
            "owner": "11111111111111111111111111111111", "lamports": 1_000_000,
            "executable": False, "data": ["AAAAAAAAAAA=", "base64"],
        }}
        with patch.object(shred, "_solana_rpc_call", new=__import__("unittest").mock.AsyncMock(return_value=response)):
            self.assertIsNone(await shred._get_shrine_launchpad_pool_state(pool, "BONK"))
            self.assertIsNone(await shred._get_shrine_launchpad_pool_state(pool, "UNKNOWN"))


class ShredStreamHealthTests(unittest.TestCase):
    def test_connection_is_reported_only_after_first_stream_event(self):
        event = types.SimpleNamespace(
            type=types.SimpleNamespace(value="PumpFunCreate"),
            data=types.SimpleNamespace(
                mint="11111111111111111111111111111111",
                bonding_curve="curve",
                creator="creator",
                metadata=types.SimpleNamespace(signature="sig", slot=123),
            ),
        )

        class FakeConfig:
            @classmethod
            def low_latency(cls):
                return cls()

        class FakeClient:
            @classmethod
            def new_with_config(cls, endpoint, config):
                return cls()

            def iter_dex_events(self, wanted):
                yield event

        fake_module = types.SimpleNamespace(
            EventType=types.SimpleNamespace(PUMP_FUN_CREATE="create", PUMP_FUN_CREATE_V2="create_v2"),
            IncludeOnlyFilter=lambda values: values,
            ShredStreamClient=FakeClient,
            ShredStreamConfig=FakeConfig,
        )
        state = {}
        output = queue.Queue()
        with patch.dict("sys.modules", {"sol_parser": fake_module}):
            shred._stream_thread(output, threading.Event(), "https://example.invalid", "token", state)

        self.assertFalse(state["preLaunchShredConnected"])
        self.assertEqual(state["preLaunchShredStatus"], "stream_ended")
        self.assertIn("preLaunchShredConnectedAt", state)
        self.assertEqual(state["preLaunchShredEventsReceived"], 1)
        self.assertEqual(output.qsize(), 1)

    def test_pumpdata_is_primary_even_when_legacy_shredstream_credentials_exist(self):
        async def run():
            state = {}
            started = __import__("asyncio").Event()

            async def settings():
                return {"pre_launch_entry": {"enabled": True}}

            async def fake_pumpdata(on_create, worker_state, seen):
                worker_state["preLaunchShredProvider"] = "pumpdata"
                worker_state["preLaunchShredStatus"] = "connecting"
                started.set()
                await __import__("asyncio").Event().wait()

            with patch.dict("os.environ", {
                "PUMP_SHREDSTREAM_ENDPOINT": "https://legacy-shred.invalid",
                "PUMP_SHREDSTREAM_TOKEN": "legacy-token",
            }):
                with patch.object(shred, "_pumpdata_create_feed", fake_pumpdata):
                    task = __import__("asyncio").create_task(
                        shred.pre_launch_shredstream_worker(settings, state)
                    )
                    await __import__("asyncio").wait_for(started.wait(), timeout=1)
                    task.cancel()
                    try:
                        await task
                    except __import__("asyncio").CancelledError:
                        pass

            self.assertEqual(state["preLaunchShredProvider"], "pumpdata")
            self.assertEqual(state["preLaunchShredStatus"], "connecting")
            self.assertEqual(state["preLaunchShredMissingEnv"], [])

        __import__("asyncio").run(run())


class PumpDataHandlerQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_pumpdata_create_ingest_is_bounded_and_runs_two_handlers_concurrently(self):
        state = {}
        feed_started = asyncio.Event()
        active = 0
        max_active = 0
        handled = []

        async def settings():
            return {"pre_launch_entry": {"enabled": True}}

        async def fake_pumpdata(on_create, worker_state, seen):
            now_ms = int(__import__("time").time() * 1000)
            for index in range(2):
                accepted = await on_create({
                    "received_at_ms": now_ms,
                    "create": {"mint": f"mint-{index}"},
                })
                self.assertTrue(accepted)
            feed_started.set()
            await asyncio.Event().wait()

        async def handler(envelope):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.05)
            handled.append(envelope["create"]["mint"])
            active -= 1

        self.assertEqual(shred.PUMPDATA_CREATE_MAX_AGE_MS, 30_000)
        self.assertEqual(shred.PUMPDATA_CREATE_HANDLER_WORKERS, 2)
        with patch.object(shred, "_pumpdata_create_feed", fake_pumpdata):
            task = asyncio.create_task(shred.pre_launch_shredstream_worker(settings, state, handler))
            await asyncio.wait_for(feed_started.wait(), timeout=1)
            for _ in range(30):
                if len(handled) == 2:
                    break
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertCountEqual(handled, ["mint-0", "mint-1"])
        self.assertEqual(max_active, 2)
        self.assertEqual(state["preLaunchPumpDataHandlerQueued"], 2)
        self.assertEqual(state["preLaunchPumpDataHandlerProcessed"], 2)
        self.assertEqual(state["preLaunchPumpDataHandlerQueueDepth"], 0)

    async def test_pumpdata_handler_queue_rejects_stale_events(self):
        state = {}
        feed_started = asyncio.Event()

        async def settings():
            return {"pre_launch_entry": {"enabled": True}}

        async def fake_pumpdata(on_create, worker_state, seen):
            accepted = await on_create({
                "received_at_ms": int(__import__("time").time() * 1000) - 31_000,
                "create": {"mint": "stale-mint"},
            })
            self.assertFalse(accepted)
            feed_started.set()
            await asyncio.Event().wait()

        async def handler(_envelope):
            self.fail("stale CREATE must not reach persistence")

        with patch.object(shred, "_pumpdata_create_feed", fake_pumpdata):
            task = asyncio.create_task(shred.pre_launch_shredstream_worker(settings, state, handler))
            await asyncio.wait_for(feed_started.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(state["preLaunchPumpDataHandlerStaleDrops"], 1)
        self.assertEqual(state.get("preLaunchPumpDataHandlerQueued", 0), 0)


if __name__ == "__main__":
    unittest.main()
