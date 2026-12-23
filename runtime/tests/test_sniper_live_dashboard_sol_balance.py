import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
API_PATH = ROOT / "api_server.py"
API = API_PATH.read_text(encoding="utf-8")
TREE = ast.parse(API)
FUNCTIONS = {
    node.name: node
    for node in ast.walk(TREE)
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
}


class LiveDashboardSolBalanceTests(unittest.TestCase):
    def test_dashboard_snapshot_embeds_separate_sol_balance_snapshot(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_dashboard_snapshot"])
        self.assertIn('"_sniper_wallet_sol_snapshot"', source)
        self.assertIn('"walletBalance": wallet_balance', source)

    def test_sol_balance_reader_is_owner_scoped_and_confirmed(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_sol_snapshot"])
        self.assertIn('"rpc/sniper_wallet_get"', source)
        self.assertIn('"getBalance"', source)
        self.assertIn('"commitment": "confirmed"', source)
        self.assertIn('"sol": lamports / 1_000_000_000', source)
        self.assertIn('"lamports": lamports', source)
        self.assertNotIn("secret", source.lower())

    def test_balance_reader_has_independent_cache_and_single_flight(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_sol_snapshot"])
        self.assertIn("_SNIPER_WALLET_SOL_CACHE_TTL_SECONDS", source)
        self.assertIn("_SNIPER_WALLET_SOL_INFLIGHT", source)
        self.assertIn("asyncio.shield(task)", source)
        self.assertIn("_SNIPER_WALLET_SOL_STALE_MAX_SECONDS", source)

    def test_rpc_failure_does_not_fail_dashboard_snapshot(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_sol_snapshot"])
        self.assertIn('"freshness": "stale"', source)
        self.assertIn('"freshness": "unavailable"', source)
        self.assertIn('"sol": None', source)

    def test_wallet_balance_endpoint_remains_available_for_full_wallet_view(self):
        self.assertIn('app.router.add_get("/api/sniper/wallet/balance", sniper_wallet_balance)', API)
        self.assertIn('app.router.add_get("/api/sniper/live-dashboard/events", sniper_live_dashboard_stream)', API)


if __name__ == "__main__":
    unittest.main()
