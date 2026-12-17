import ast
from pathlib import Path
import unittest


class ParkedSellRouteDispatchTests(unittest.TestCase):
    def test_parked_sell_executes_the_route_that_passed_preflight(self):
        source = (
            Path(__file__).resolve().parents[1] / "api_server.py"
        ).read_text(encoding="utf-8")
        module = ast.parse(source)
        endpoint = next(
            node for node in module.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "sniper_wallet_parked_sell"
        )

        preflight_assignment = next(
            node for node in ast.walk(endpoint)
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Await)
            and isinstance(node.value.value, ast.Call)
            and isinstance(node.value.value.func, ast.Name)
            and node.value.value.func.id == "_prepare_safe_live_sell_chunk"
        )
        self.assertTrue(
            any(isinstance(target, ast.Tuple)
                and [item.id for item in target.elts if isinstance(item, ast.Name)]
                == ["chunk", "unit", "pool"]
                for target in preflight_assignment.targets)
        )

        submit_call = next(
            node for node in ast.walk(endpoint)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "submit_live_order"
        )
        keywords = {item.arg: item.value for item in submit_call.keywords}
        self.assertIsInstance(keywords.get("pool"), ast.Name)
        self.assertEqual(keywords["pool"].id, "pool")
        self.assertIsInstance(keywords.get("allow_manual_exit"), ast.Constant)
        self.assertIs(keywords["allow_manual_exit"].value, True)
        self.assertIsInstance(keywords.get("preflight_verified"), ast.Constant)
        self.assertIs(keywords["preflight_verified"].value, True)


if __name__ == "__main__":
    unittest.main()
