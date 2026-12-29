import queue
import threading
import types
import unittest
from unittest.mock import patch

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
            self.assertIn(state["preLaunchShredStatus"], {"connecting", "pumpdata_reconnecting"})
            self.assertIn("PUMP_SHREDSTREAM_ENDPOINT", state["preLaunchShredMissingEnv"])
            self.assertIn("PUMP_SHREDSTREAM_TOKEN", state["preLaunchShredMissingEnv"])

        __import__("asyncio").run(run())


if __name__ == "__main__":
    unittest.main()
