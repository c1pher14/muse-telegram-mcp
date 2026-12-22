"""Phone-proof Mini App perf drills: timing, granular invalidation,
host route manifest (stream-active 401), stale-not-popped chats."""
import asyncio
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("OWNER_ID", "111111111")
import tg_miniapp as mini


class TestRouteManifest(unittest.TestCase):
    def test_stream_active_and_visibility_are_own_paths(self):
        # Live 401 root cause: host allowlist omitted these, request fell
        # through to Bearer middleware. OWN_PATHS is the contract hosts
        # must route before auth middleware.
        for path in ("/tg-stream-active", "/tg-visibility", "/tg-chats",
                     "/tg-chat", "/tg-stream-status"):
            self.assertIn(path, mini.OWN_PATHS)
            self.assertTrue(mini._is_own_path(path))


class TestGranularInvalidation(unittest.TestCase):
    def setUp(self):
        mini._CHAT_CACHE.clear()
        mini._CHATS_CACHE.clear()

    def _seed(self, bot, target):
        key = (bot, target, 100, 0, True)
        mini._CHAT_CACHE[key] = {
            "payload": {"messages": [], "openedTarget": target},
            "fetched_at": time.time(),
        }
        return key

    def test_targeted_drop_keeps_other_chats(self):
        a = self._seed("bot", "Chat A")
        b = self._seed("bot", "Chat B")
        mini._invalidate_chat_cache("bot", "Chat A")
        self.assertNotIn(a, mini._CHAT_CACHE)
        self.assertIn(b, mini._CHAT_CACHE)

    def test_full_drop_clears_bot_only(self):
        self._seed("bot", "Chat A")
        other = self._seed("other", "Chat A")
        mini._invalidate_chat_cache("bot")
        self.assertIn(other, mini._CHAT_CACHE)
        self.assertEqual(
            [k for k in mini._CHAT_CACHE if k[0] == "bot"], [])

    def test_mark_chats_stale_keeps_list_servable(self):
        mini._CHATS_CACHE["bot"] = {
            "chats": [{"title": "x"}], "threadUrl": "",
            "fetched_at": time.time()}
        mini._mark_chats_stale("bot")
        self.assertIn("bot", mini._CHATS_CACHE)
        self.assertEqual(mini._CHATS_CACHE["bot"]["fetched_at"], 0.0)


class TestTiming(unittest.TestCase):
    def test_summary_percentiles(self):
        mini._TIMINGS.clear()
        for ms in (1, 2, 3, 4, 100):
            mini._record_timing("tg-chat", "fresh", ms)
        mini._record_timing("tg-chat", "miss", 3000)
        summary = mini._timing_summary()
        self.assertEqual(summary["tg-chat:fresh"]["n"], 5)
        self.assertEqual(summary["tg-chat:fresh"]["p50_ms"], 3)
        self.assertEqual(summary["tg-chat:miss"]["p95_ms"], 3000)


class TestServeChatCacheState(unittest.TestCase):
    def test_fresh_hit_fast_and_labeled(self):
        mini._CHAT_CACHE.clear()
        key = ("bot", "Chat A", 100, 0, True)
        mini._CHAT_CACHE[key] = {
            "payload": {"messages": [{"role": "user", "text": "hi"}],
                        "openedTarget": "Chat A"},
            "fetched_at": time.time()}
        sent = []

        async def send(msg):
            sent.append(msg)

        t0 = time.monotonic()
        asyncio.run(mini._serve_chat(
            send, "bot", {"target": "Chat A", "first_page": "1"}, False))
        elapsed_ms = (time.monotonic() - t0) * 1000
        self.assertLess(elapsed_ms, 300)
        body = b"".join(m.get("body", b"") for m in sent)
        self.assertIn(b'"cache": "fresh"', body)


if __name__ == "__main__":
    unittest.main()


class TestStalePaintServer(unittest.TestCase):
    def setUp(self):
        mini._CHAT_CACHE.clear()
        mini._CHAT_CACHE_EPOCH.clear()

    def test_commit_refuses_shorter_page(self):
        key = ("bot", "Chat A", 100, 0, False)
        full = {"messages": [{"role": "user", "text": "one"},
                             {"role": "assistant", "text": "reply1"},
                             {"role": "user", "text": "two"},
                             {"role": "assistant", "text": "reply2"}],
                "count": 4, "openedTarget": "Chat A"}
        stale = {"messages": [{"role": "user", "text": "one"},
                              {"role": "user", "text": "two"}],
                 "count": 2, "openedTarget": "Chat A"}
        self.assertTrue(mini._chat_cache_commit(key, full, 0))
        self.assertFalse(mini._chat_cache_commit(key, stale, 0))
        self.assertEqual(len(mini._CHAT_CACHE[key]["payload"]["messages"]), 4)

    def test_fresh_param_serves_stale_never_blocks(self):
        # Consensus 2026-12-22: cached page never blocks behind a turn,
        # fresh=1 included; stale serve + background refresh converges.
        mini._CHAT_CACHE.clear()
        key = ("bot", "Chat A", 100, 0, True)
        mini._CHAT_CACHE[key] = {
            "payload": {"messages": [{"role": "user", "text": "hi"}],
                        "openedTarget": "Chat A"},
            "fetched_at": time.time() - 10000}  # past max-stale too
        sent = []
        async def send(msg):
            sent.append(msg)
        t0 = time.monotonic()
        asyncio.run(mini._serve_chat(
            send, "bot",
            {"target": "Chat A", "first_page": "1", "fresh": "1"}, False))
        self.assertLess((time.monotonic() - t0) * 1000, 300)
        body = b"".join(m.get("body", b"") for m in sent)
        self.assertIn(b'"cache": "stale"', body)


class TestAttachmentByteCache(unittest.TestCase):
    def test_put_get_and_lru_bound(self):
        mini._ATTACHMENT_CACHE.clear()
        mini._attachment_cache_put("k1", "image/png", b"abc")
        self.assertEqual(mini._attachment_cache_get("k1"), ("image/png", b"abc"))
        for i in range(40):
            mini._attachment_cache_put("k%d" % i, "image/png", b"x")
        self.assertLessEqual(len(mini._ATTACHMENT_CACHE), 32)


class TestChatsCachePersist(unittest.TestCase):
    def test_loaded_entries_serve_stale(self):
        import json as _json, tempfile
        mini._CHATS_CACHE.clear()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            _json.dump({"bot": {"chats": [{"title": "x"}], "threadUrl": ""}}, f)
            path = f.name
        old = mini._CHATS_CACHE_FILE
        mini._CHATS_CACHE_FILE = path
        try:
            mini._load_chats_cache()
        finally:
            mini._CHATS_CACHE_FILE = old
            os.unlink(path)
        self.assertEqual(mini._CHATS_CACHE["bot"]["fetched_at"], 0.0)
