import asyncio
import queue
import time
import threading
import types
import unittest
from unittest.mock import AsyncMock, patch

import pre_launch_shredstream as shred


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

    def test_shredstream_reconnect_backoff_is_bounded(self):
        from pathlib import Path
        source = (Path(__file__).parents[1] / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn("RECONNECT_BASE_SECONDS = 1.0", source)
        self.assertIn("RECONNECT_MAX_SECONDS = 30.0", source)
        self.assertIn("next_reconnect_at = time.monotonic() + reconnect_backoff_seconds", source)
        self.assertIn("min(\n                        RECONNECT_MAX_SECONDS, reconnect_backoff_seconds * 2", source)

    def test_shredstream_dedup_cache_has_hard_memory_cap(self):
        from pathlib import Path
        source = (Path(__file__).parents[1] / "pre_launch_shredstream.py").read_text(encoding="utf-8")
        self.assertIn("DEDUP_MAXSIZE = 4096", source)
        self.assertIn("while len(seen) > DEDUP_MAXSIZE", source)

    def test_confirmation_worker_drops_stale_rows_before_signature_rpc(self):
        async def run():
            state = {}
            paths = []
            received_at_ms = int(time.time() * 1000) - 16_000

            async def settings():
                return {"pre_launch_entry": {"enabled": True}}

            async def request(method, path, payload=None):
                paths.append(path)
                if path == "rpc/sniper_pre_launch_create_pending_v2":
                    return [{
                        "mint": "11111111111111111111111111111111",
                        "creation_signature": "stale-signature",
                        "creation_slot": 123,
                        "bonding_curve": "curve",
                        "received_at_ms": received_at_ms,
                    }]
                raise AssertionError(path)

            async def stop_after_one_batch(_seconds):
                raise asyncio.CancelledError()

            with patch.object(
                shred, "fetch_signature_status",
                new=AsyncMock(side_effect=AssertionError("stale event must not trigger RPC")),
            ):
                with self.assertRaises(asyncio.CancelledError):
                    await shred.pre_launch_confirmation_worker(
                        request, state, settings_loader=settings, sleep=stop_after_one_batch
                    )

            self.assertEqual(paths, ["rpc/sniper_pre_launch_create_pending_v2"])
            self.assertEqual(state["preLaunchConfirmStaleSkipped"], 1)

        asyncio.run(run())

    def test_missing_credentials_are_reported_by_worker(self):
        async def run():
            state = {}
            async def settings():
                return {"pre_launch_entry": {"enabled": True}}
            with patch.dict("os.environ", {}, clear=True):
                task = __import__("asyncio").create_task(
                    shred.pre_launch_shredstream_worker(settings, state)
                )
                await __import__("asyncio").sleep(0.05)
                task.cancel()
                try:
                    await task
                except __import__("asyncio").CancelledError:
                    pass
            self.assertEqual(state["preLaunchShredStatus"], "awaiting_free_feed_fallback")
            self.assertIn("PUMP_SHREDSTREAM_ENDPOINT", state["preLaunchShredMissingEnv"])
            self.assertIn("PUMP_SHREDSTREAM_TOKEN", state["preLaunchShredMissingEnv"])

        __import__("asyncio").run(run())


if __name__ == "__main__":
    unittest.main()
