import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from proxy_filter import is_proxied, should_record  # noqa: E402


class IsProxiedTest(unittest.TestCase):
    def test_direct(self):
        self.assertFalse(is_proxied("DIRECT"))

    def test_direct_with_strategy_group(self):
        self.assertFalse(is_proxied("DIRECT > 自动选择"))
        self.assertFalse(is_proxied("DIRECT > 漏网之鱼"))

    def test_proxy_node(self):
        self.assertTrue(is_proxied("HK 01"))
        self.assertTrue(is_proxied("TW 02 > 自动选择"))
        self.assertTrue(is_proxied("日本 01 > PROXY"))

    def test_first_segment_wins(self):
        self.assertTrue(is_proxied("HK 01 > DIRECT"))
        self.assertTrue(is_proxied("自动选择 > 节点组"))

    def test_empty(self):
        self.assertFalse(is_proxied(""))
        self.assertFalse(is_proxied(None))
        self.assertFalse(is_proxied([]))
        self.assertFalse(is_proxied(" > 自动选择"))

    def test_whitespace(self):
        self.assertTrue(is_proxied("  HK 01  >  自动选择  "))
        self.assertFalse(is_proxied("   DIRECT   "))
        self.assertFalse(is_proxied("   "))

    def test_direct_case_insensitive(self):
        self.assertFalse(is_proxied("direct"))
        self.assertFalse(is_proxied("Direct > 自动选择"))

    def test_direct_not_matched_as_prefix(self):
        self.assertTrue(is_proxied("DIRECT-HK"))
        self.assertTrue(is_proxied("DIRECTLY"))


class ShouldRecordTest(unittest.TestCase):
    def test_default_skips_direct(self):
        self.assertFalse(should_record("DIRECT"))
        self.assertFalse(should_record(""))

    def test_default_keeps_proxied(self):
        self.assertTrue(should_record("HK 01 > 自动选择"))

    def test_record_direct_override(self):
        self.assertTrue(should_record("DIRECT", record_direct=True))
        self.assertTrue(should_record(None, record_direct=True))
        self.assertTrue(should_record("HK 01", record_direct=True))


if __name__ == "__main__":
    unittest.main()
