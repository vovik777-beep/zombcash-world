from pathlib import Path
import unittest


class DashboardSSEFramingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (
            Path(__file__).resolve().parents[1] / "api_server.py"
        ).read_text(encoding="utf-8")

    def test_snapshot_event_uses_real_sse_line_delimiters(self):
        self.assertIn(
            'response.write(("event: snapshot\\ndata: " + encoded + "\\n\\n").encode("utf-8"))',
            self.source,
        )
        self.assertNotIn('event: snapshot\\\\ndata:', self.source)

    def test_degraded_event_uses_real_sse_line_delimiters(self):
        self.assertIn(
            'response.write(b"event: degraded\\ndata: {}\\n\\n")',
            self.source,
        )
        self.assertNotIn('event: degraded\\\\ndata:', self.source)


if __name__ == "__main__":
    unittest.main()
