"""Regression tests: synthetic outage, never contact the live database."""
import ast
import asyncio
import json
import logging
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from supabase_circuit import SupabaseCircuit, supabase_outage_reason
from supabase_priority import PriorityRequestGate, priority_context, current_priority_name


class Clock:
    now = 100.0
    def __call__(self):
        return self.now
    def advance(self, seconds):
        self.now += seconds


class CircuitTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.circuit = SupabaseCircuit(clock=self.clock, jitter_ratio=0.0)

    def test_cooldown_single_probe_and_two_confirmations(self):
        c = self.circuit
        token = c.admit()
        self.assertTrue(c.fail("timeout", token))
        for _ in range(1000):
            with self.assertRaisesRegex(RuntimeError, "backoff"):
                c.admit()
        self.assertEqual(c.snapshot()["suppressedRequests"], 1000)
        self.clock.advance(59)
        self.assertIsNone(c.claim_probe())
        self.clock.advance(1)
        probe = c.claim_probe()
        self.assertIsNotNone(probe)
        self.assertIsNone(c.claim_probe())
        self.assertFalse(c.finish_probe(probe, ok=True))
        self.assertFalse(c.available())
        self.clock.advance(15)
        self.assertTrue(c.finish_probe(c.claim_probe(), ok=True))
        self.assertTrue(c.available())
        self.assertEqual(c.snapshot()["state"], "recovering")
        with self.assertRaisesRegex(RuntimeError, "backoff"):
            c.admit(token)

    def test_repeated_failure_does_not_extend_and_failed_probe_doubles(self):
        c = self.circuit
        token = c.admit()
        c.fail("one", token)
        self.clock.advance(30)
        self.assertFalse(c.fail("late_old_failure", token))
        self.assertEqual(c.snapshot()["retryInSeconds"], 30)
        self.clock.advance(30)
        c.finish_probe(c.claim_probe(), ok=False, reason="still_down")
        self.assertEqual(c.snapshot()["retryInSeconds"], 120)
        for delay in (120, 240, 480, 600):
            self.clock.advance(delay)
            c.finish_probe(c.claim_probe(), ok=False)
        self.assertEqual(c.snapshot()["retryInSeconds"], 600)

    def test_failed_second_probe_requires_two_new_successes(self):
        c = self.circuit
        c.fail("timeout", c.admit())
        self.clock.advance(60)
        c.finish_probe(c.claim_probe(), ok=True)
        self.clock.advance(15)
        c.finish_probe(c.claim_probe(), ok=False)
        self.assertEqual(c.snapshot()["successfulProbes"], 0)
        self.clock.advance(120)
        c.finish_probe(c.claim_probe(), ok=True)
        self.assertFalse(c.available())

    def test_ramp_limited_and_returns_to_normal(self):
        c = self.circuit
        c.fail("timeout", c.admit())
        self.clock.advance(60)
        c.finish_probe(c.claim_probe(), ok=True)
        self.clock.advance(15)
        c.finish_probe(c.claim_probe(), ok=True)
        token = c.admit()
        self.assertEqual([c.dispatch_delay(token) for _ in range(4)], [0, 0.25, 0.5, 0.75])
        self.clock.advance(30)
        self.assertEqual(c.dispatch_delay(token), 0)

    def test_restart_requires_probe_before_database_work(self):
        c = self.circuit
        c.require_initial_probe()
        self.assertFalse(c.available())
        self.assertIsNotNone(c.claim_probe())
        self.assertIsNone(c.claim_probe())

    def test_backoff_and_confirmation_delays_have_bounded_jitter(self):
        low = SupabaseCircuit(clock=self.clock, jitter_ratio=0.1, random_fn=lambda: 0.0)
        high = SupabaseCircuit(clock=self.clock, jitter_ratio=0.1, random_fn=lambda: 1.0)

        low.fail("timeout", low.admit())
        high.fail("timeout", high.admit())
        self.assertEqual(low.snapshot()["retryInSeconds"], 54)
        self.assertEqual(high.snapshot()["retryInSeconds"], 66)

        self.clock.advance(54)
        probe = low.claim_probe()
        self.assertIsNotNone(probe)
        low.finish_probe(probe, ok=True)
        self.assertEqual(low.snapshot()["retryInSeconds"], 14)

    def test_only_database_errors_trip(self):
        for status in (401, 408, 429, 500, 502, 503, 504):
            self.assertTrue(supabase_outage_reason(status, ""))
        for code in ("57014", "53300", "57P01", "08006", "PGRST003"):
            self.assertTrue(supabase_outage_reason(400, json.dumps({"code": code})))
        self.assertIsNone(supabase_outage_reason(400, '{"code":"P0001"}'))
        self.assertIsNone(supabase_outage_reason(409, '{"code":"23505"}'))


class Response:
    def __init__(self, status, raw, ready=None):
        self.status, self.raw, self.ready = status, raw, ready
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    async def text(self):
        if self.ready:
            await self.ready.wait()
        return self.raw


class FakeSession:
    closed = False
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


def transport_namespace(session, clock):
    # Compile the production transport functions themselves without importing
    # the entire API (and without reading secrets or starting background tasks).
    source = Path(__file__).resolve().parents[1] / "api_server.py"
    tree = ast.parse(source.read_text())
    names = {"_supabase_request", "_record_supabase_outage",
             "_supabase_live_prepare_gate_error", "_supabase_recovery_worker"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    ns = dict(asyncio=asyncio, os=os, time=time, json=json, aiohttp=aiohttp,
              ClientTimeout=aiohttp.ClientTimeout, log=logging.getLogger(__name__),
              supabase_outage_reason=supabase_outage_reason,
              _SUPABASE_CIRCUIT=SupabaseCircuit(clock=clock, jitter_ratio=0.0),
              _SUPABASE_SESSION=session, _SUPABASE_REQUEST_GATE=PriorityRequestGate(2),
              priority_context=priority_context, current_priority_name=current_priority_name)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), ns)
    return ns


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"SUPABASE_URL": "https://example.invalid",
                                         "SUPABASE_SERVICE_ROLE_KEY": "synthetic"})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_concurrent_success_cannot_reopen_circuit(self):
        ready = asyncio.Event()
        session = FakeSession([Response(200, '{"ok":true}', ready), Response(500, '{"code":"57014"}')])
        ns = transport_namespace(session, Clock())
        req = ns["_supabase_request"]
        lucky = asyncio.create_task(req("POST", "rpc/test_write"))
        await asyncio.sleep(0.01)
        with self.assertRaisesRegex(RuntimeError, "backoff"):
            await req("GET", "test_read")
        ready.set()
        self.assertEqual(await lucky, {"ok": True})
        self.assertFalse(ns["_SUPABASE_CIRCUIT"].available())
        result = await asyncio.gather(*(req("POST", "rpc/test_write") for _ in range(100)), return_exceptions=True)
        self.assertTrue(all(isinstance(x, RuntimeError) for x in result))
        self.assertEqual(len(session.calls), 2)

    async def test_transport_error_never_retries_write(self):
        session = FakeSession([asyncio.TimeoutError()])
        ns = transport_namespace(session, Clock())
        with self.assertRaisesRegex(RuntimeError, "backoff"):
            await ns["_supabase_request"]("POST", "rpc/test_write")
        self.assertEqual(len(session.calls), 1)
        self.assertFalse(ns["_SUPABASE_CIRCUIT"].available())

    async def test_business_rejection_does_not_pause_database(self):
        session = FakeSession([Response(400, '{"code":"P0001","message":"live_max_open_positions_reached"}')])
        ns = transport_namespace(session, Clock())
        with self.assertRaisesRegex(RuntimeError, "live_max_open_positions_reached"):
            await ns["_supabase_request"]("POST", "rpc/sniper_live_order_prepare")
        self.assertTrue(ns["_SUPABASE_CIRCUIT"].available())

    async def test_probes_only_read_one_row_and_confirm_twice(self):
        clock = Clock()
        session = FakeSession([Response(200, "[]"), Response(200, "[]")])
        ns = transport_namespace(session, clock)
        c = ns["_SUPABASE_CIRCUIT"]
        c.fail("timeout", c.admit())
        clock.advance(60)
        # Drive the production probe loop with a virtual clock, no real sleeps.
        sleeps = 0
        async def advance(seconds):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 2:
                raise asyncio.CancelledError
            clock.advance(15)
        class VirtualAsyncio:
            CancelledError = asyncio.CancelledError
            sleep = staticmethod(advance)
        ns["asyncio"] = VirtualAsyncio
        with self.assertRaises(asyncio.CancelledError):
            await ns["_supabase_recovery_worker"]()
        self.assertTrue(c.available())
        self.assertEqual(len(session.calls), 2)
        for method, url, kwargs in session.calls:
            self.assertEqual(method, "GET")
            self.assertTrue(url.endswith("/survivor_profiles"))
            self.assertEqual(kwargs["params"], {"select": "telegram_id", "limit": "1"})
            self.assertNotIn("json", kwargs)


if __name__ == "__main__":
    unittest.main()
