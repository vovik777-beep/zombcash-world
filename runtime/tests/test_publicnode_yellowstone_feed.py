import unittest

from publicnode_yellowstone_feed import _event_name


class PublicNodeShadowFeedTests(unittest.TestCase):
    def test_event_name_handles_enum_and_string(self):
        class Kind:
            value = "PumpFunBuy"
        class Event:
            type = Kind()
        self.assertEqual(_event_name(Event()), "PumpFunBuy")

    def test_event_name_handles_missing_type(self):
        class Event:
            type = None
        self.assertEqual(_event_name(Event()), "")


if __name__ == "__main__":
    unittest.main()
