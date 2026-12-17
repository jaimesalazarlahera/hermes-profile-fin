"""Regression tests for t212_research quality gates."""
import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "t212_research.py"
spec = importlib.util.spec_from_file_location("t212_research_under_test", SCRIPT)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


class ResearchQualityTests(unittest.TestCase):
    def test_junk_and_short_pages_are_rejected(self):
        self.assertTrue(module._looks_like_junk("Connecting: 1.2.3.4\nForwarded: x"))
        self.assertTrue(module._looks_like_junk("Relevance Inspector IgnoreOpen"))
        self.assertTrue(module._looks_like_junk("Javascript is required"))
        self.assertFalse(module._looks_like_junk("Fund objective: track the index"))
        self.assertTrue(module._usable_content("real readable research " * 40))
        self.assertFalse(module._usable_content("too short"))

    def test_query_title_is_rejected(self):
        item = {"query": "ETF outlook 2026", "title": " ETF outlook 2026 ", "description": ""}
        self.assertFalse(module._usable_search_result(item))

    def test_dedupe_removes_duplicate_urls_and_normalized_duplicates(self):
        items = [
            {"url": "https://a", "title": "T1", "description": "D1"},
            {"url": "https://a", "title": "different", "description": "different"},
            {"url": "https://b", "title": "T2", "description": "D2"},
            {"url": "https://c", "title": " t2 ", "description": "  d2  "},
        ]
        out = module._dedupe_results(items)
        self.assertEqual([x["url"] for x in out], ["https://a", "https://b"])

    def test_junk_extraction_is_not_retried(self):
        async def fake_extract(urls, char_limit=None):
            return json.dumps({"results": [
                {"url": urls[0], "content": "Connecting: 1.2.3.4", "error": ""},
                {"url": urls[1], "content": "real fund factsheet " * 50, "error": ""},
            ]})

        with patch.object(module, "web_extract_tool", new=AsyncMock(side_effect=fake_extract)) as mocked:
            result = asyncio.run(module.extract(["https://a", "https://b"]))
        self.assertEqual(mocked.await_count, 1)
        self.assertEqual(result[0]["content"], "")
        self.assertIn("junk or interstitial", result[0]["error"])
        self.assertGreater(len(result[1]["content"]), 200)

    def test_transient_429_retries_only_failed_url(self):
        calls = []

        async def fake_extract(urls, char_limit=None):
            calls.append(list(urls))
            if len(calls) == 1:
                return json.dumps({"results": [
                    {"url": urls[0], "content": "", "error": "HTTP 429 rate limited"},
                    {"url": urls[1], "content": "real content", "error": ""},
                ]})
            return json.dumps({"results": [{"url": urls[0], "content": "recovered content", "error": ""}]})

        async def no_wait(_seconds):
            return None

        with patch.object(module, "web_extract_tool", new=AsyncMock(side_effect=fake_extract)), \
             patch.object(module.asyncio, "sleep", new=no_wait):
            result = asyncio.run(module.extract(["https://a", "https://b"]))
        self.assertEqual(calls, [["https://a", "https://b"], ["https://a"]])
        self.assertEqual(result[0]["content"], "recovered content")
        self.assertEqual(result[1]["content"], "real content")




class ResearchFallbackTests(unittest.TestCase):
    """When the top extraction batch is all junk/interstitial, fall back to the
    next-ranked candidates instead of reporting 'no usable content'."""

    def _run_fallback(self, first_content, urls, real_content):
        calls = []

        async def fake_web_extract(urls_arg, char_limit=None):
            calls.append(list(urls_arg))
            content = first_content if len(calls) == 1 else real_content
            return json.dumps({"results": [
                {"url": u, "content": content, "error": ""} for u in urls_arg
            ]})

        async def no_wait(_seconds):
            return None

        original_tool, original_sleep = module.web_extract_tool, module.asyncio.sleep
        module.web_extract_tool = fake_web_extract
        module.asyncio.sleep = no_wait
        try:
            return asyncio.run(module.extract_with_fallback(urls)), calls
        finally:
            module.web_extract_tool, module.asyncio.sleep = original_tool, original_sleep

    def test_falls_back_when_first_batch_is_junk(self):
        result, calls = self._run_fallback(
            "Connecting: 1.2.3.4\nForwarded: x",
            ["u1", "u2", "u3", "u4", "u5", "u6"],
            "real fund factsheet content " * 40,
        )
        self.assertEqual(calls, [["u1", "u2", "u3"], ["u4", "u5", "u6"]])
        self.assertEqual(len(result), 6)
        self.assertTrue(all(len(r["content"]) > 200 for r in result[3:]))

    def test_no_fallback_when_first_batch_has_usable(self):
        result, calls = self._run_fallback(
            "real readable content " * 40,
            ["u1", "u2", "u3", "u4"],
            "real readable content " * 40,
        )
        self.assertEqual(calls, [["u1", "u2", "u3"]])
        self.assertEqual(len(result), 3)

    def test_no_fallback_when_fewer_than_four_candidates(self):
        result, calls = self._run_fallback(
            "Connecting: 1.2.3.4", ["u1", "u2", "u3"], "real content " * 40,
        )
        self.assertEqual(calls, [["u1", "u2", "u3"]])
        self.assertEqual(len(result), 3)
        self.assertTrue(all(r["content"] == "" for r in result))


if __name__ == "__main__":
    unittest.main(verbosity=2)
