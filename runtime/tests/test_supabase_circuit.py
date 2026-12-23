"""Regression tests: Supabase outages do not activate a request-blocking circuit."""
import ast
import asyncio
import json
import logging
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from supabase_priority import PriorityRequestGate, priority_context, current_priority_name


class Response:
    def __init__(self, status, raw):
        self.status, self.raw = status, raw
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False
    async def text(self):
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


class ImmediateGate:
    async def acquire(self):
        return 0.0
    async def release(self):
        return None
    def snapshot(self):
        return {"active": 0, "queued": 0}


def transport_namespace(session):
    # Compile production transport functions without importing the API app,
    # reading secrets, starting workers, or contacting the live database.
    source = Path(__file__).resolve().parents[1] / "api_server.py"
    tree = ast.parse(source.read_text())
    names = {"_supabase_request", "_supabase_live_prepare_gate_error"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    ns = dict(asyncio=asyncio, os=os, time=__import__("time"), json=json, aiohttp=aiohttp,
              ClientTimeout=aiohttp.ClientTimeout, log=logging.getLogger(__name__),
              _SUPABASE_SESSION=session, _SUPABASE_REQUEST_GATE=ImmediateGate(),
              priority_context=priority_context, current_priority_name=current_priority_name,
              _SUPABASE_CIRCUIT=type("DisabledCircuit", (), {
                  "available": staticmethod(lambda: True),
                  "snapshot": staticmethod(lambda: {"state": "disabled", "available": True,
                      "reason": None, "retryInSeconds": 0, "successfulProbes": 0,
                      "suppressedRequests": 0})
              })())
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), "exec"), ns)
    return ns


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict(os.environ, {"SUPABASE_URL": "https://example.invalid",
                                           "SUPABASE_SERVICE_ROLE_KEY": "synthetic"})
        self.env.start()
        self.addCleanup(self.env.stop)

    async def test_http_500_does_not_block_later_requests(self):
        session = FakeSession([Response(500, '{"code":"57014"}'), Response(200, '{"ok":true}')])
        req = transport_namespace(session)["_supabase_request"]
        with self.assertRaisesRegex(RuntimeError, "Supabase request failed"):
            await req("GET", "test_read")
        self.assertEqual(await req("GET", "test_read"), {"ok": True})
        self.assertEqual(len(session.calls), 2)

    async def test_transport_failure_does_not_block_later_requests_or_replay_write(self):
        session = FakeSession([asyncio.TimeoutError(), Response(200, '{"ok":true}')])
        req = transport_namespace(session)["_supabase_request"]
        with self.assertRaisesRegex(RuntimeError, "Supabase transport failure"):
            await req("POST", "rpc/test_write", payload={"value": 1})
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(await req("GET", "test_read"), {"ok": True})
        self.assertEqual(len(session.calls), 2)

    async def test_business_rejection_does_not_pause_database(self):
        session = FakeSession([
            Response(400, '{"code":"P0001","message":"live_max_open_positions_reached"}'),
            Response(200, '{"ok":true}')
        ])
        req = transport_namespace(session)["_supabase_request"]
        with self.assertRaisesRegex(RuntimeError, "live_max_open_positions_reached"):
            await req("POST", "rpc/sniper_live_order_prepare", payload={})
        self.assertEqual(await req("GET", "test_read"), {"ok": True})
        self.assertEqual(len(session.calls), 2)


if __name__ == "__main__":
    unittest.main()
