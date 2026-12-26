import json
import threading
import unittest

from pre_launch_metrics import PreLaunchMetrics


class PreLaunchMetricsTests(unittest.TestCase):
    def test_samples_are_bounded_and_percentiles_are_reported(self):
        metrics = PreLaunchMetrics(sample_capacity=32)
        for value in range(40):
            metrics.observe_ms("rpc_request", value)
        result = metrics.snapshot()
        self.assertEqual(result["latency_ms"]["rpc_request"]["count"], 32)
        self.assertEqual(result["latency_ms"]["rpc_request"]["p50_ms"], 23.0)
        self.assertEqual(result["latency_ms"]["rpc_request"]["p95_ms"], 38.0)
        self.assertEqual(result["latency_ms"]["rpc_request"]["max_ms"], 39.0)
        self.assertEqual(result["sample_capacity"], 32)
        json.dumps(result)

    def test_counters_are_thread_safe(self):
        metrics = PreLaunchMetrics()
        threads = [
            threading.Thread(target=lambda: [metrics.increment("events_received") for _ in range(1000)])
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(metrics.snapshot()["counters"]["events_received"], 4000)

    def test_invalid_samples_and_non_finite_gauges_are_ignored(self):
        metrics = PreLaunchMetrics()
        metrics.observe_ms("rpc_request", -1)
        metrics.observe_ms("rpc_request", float("nan"))
        metrics.set_gauge("queue_depth", float("inf"))
        result = metrics.snapshot()
        self.assertNotIn("rpc_request", result["latency_ms"])
        self.assertNotIn("queue_depth", result["gauges"])


if __name__ == "__main__":
    unittest.main()
