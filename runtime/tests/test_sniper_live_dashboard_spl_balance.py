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


class LiveDashboardSplBalanceTests(unittest.TestCase):
    def test_dashboard_snapshot_embeds_separate_token_balance_snapshot(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_dashboard_snapshot"])
        self.assertIn("_sniper_wallet_token_snapshot(", source)
        self.assertIn('"walletTokenBalances": wallet_token_balances', source)
        self.assertIn("asyncio.gather(", source)

    def test_token_reader_is_owner_scoped_confirmed_and_covers_both_programs(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_token_snapshot"])
        self.assertIn('"rpc/sniper_wallet_get"', source)
        self.assertIn('"getTokenAccountsByOwner"', source)
        self.assertIn('"commitment": "confirmed"', source)
        self.assertIn("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", source)
        self.assertIn("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb", source)
        self.assertIn('"rawAmount": raw', source)
        self.assertNotIn("secret", source.lower())

    def test_token_reader_aggregates_raw_units_per_mint(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_token_snapshot"])
        self.assertIn('totals.setdefault(mint, {"raw": 0, "decimals": decimals, "accounts": 0})', source)
        self.assertIn('item["raw"] += amount_int', source)
        self.assertIn('"accounts": item["accounts"]', source)

    def test_token_reader_has_independent_cache_single_flight_and_stale_fallback(self):
        source = ast.get_source_segment(API, FUNCTIONS["_sniper_wallet_token_snapshot"])
        self.assertIn("_SNIPER_WALLET_TOKEN_CACHE_TTL_SECONDS", source)
        self.assertIn("_SNIPER_WALLET_TOKEN_INFLIGHT", source)
        self.assertIn("asyncio.shield(task)", source)
        self.assertIn("_SNIPER_WALLET_TOKEN_STALE_MAX_SECONDS", source)
        self.assertIn('"freshness": "stale"', source)
        self.assertIn('"freshness": "unavailable"', source)

    def test_full_wallet_endpoint_remains_separate_and_unchanged(self):
        self.assertIn('app.router.add_get("/api/sniper/wallet/balance", sniper_wallet_balance)', API)
        source = ast.get_source_segment(API, FUNCTIONS["sniper_wallet_balance"])
        self.assertIn('"parkedPositions": parked_positions', source)
        self.assertIn('"tokens": tokens', source)


if __name__ == "__main__":
    unittest.main()
