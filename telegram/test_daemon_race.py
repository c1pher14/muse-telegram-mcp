"""Racing native-vs-browser first-reply-wins drills.

Exactly-once delivery claim, late winner, failure-then-win, and
duplicate redelivery through process_text_turn with stubbed paths.
"""
import importlib.util
import os
import threading
import time
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("BOT_USERNAME", "testbot")
os.environ.setdefault("MUSE_SHIM_URL", "http://127.0.0.1:9")

_spec = importlib.util.spec_from_file_location(
    "daemon_race",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "telegram-daemon.py"))
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)


def delayed(delay, outcome):
    def fn():
        time.sleep(delay)
        return outcome
    return fn


class TestFirstReplyWins(unittest.TestCase):
    def test_native_wins_fast(self):
        out = d._first_reply_wins(
            delayed(0.01, {"ok": True, "bubbles": ["native"]}),
            delayed(0.3, {"ok": True, "bubbles": ["browser"]}))
        self.assertEqual(out["winner"], "native")
        self.assertEqual(out["bubbles"], ["native"])

    def test_browser_wins_when_native_slow(self):
        out = d._first_reply_wins(
            delayed(0.3, {"ok": True, "bubbles": ["native"]}),
            delayed(0.01, {"ok": True, "bubbles": ["browser"]}))
        self.assertEqual(out["winner"], "browser")

    def test_both_finish_together_exactly_one_winner(self):
        barrier = threading.Barrier(2)

        def make(name):
            def fn():
                barrier.wait(timeout=5)
                return {"ok": True, "bubbles": [name]}
            return fn

        for _ in range(20):
            out = d._first_reply_wins(make("native"), make("browser"))
            self.assertIn(out["winner"], ("native", "browser"))
            self.assertEqual(out["bubbles"], [out["winner"]])

    def test_failure_does_not_end_race(self):
        out = d._first_reply_wins(
            delayed(0.01, {"ok": False, "bubbles": None, "error": "down"}),
            delayed(0.1, {"ok": True, "bubbles": ["browser"]}))
        self.assertEqual(out["winner"], "browser")

    def test_exception_in_racer_is_contained(self):
        def boom():
            raise RuntimeError("kaboom")
        out = d._first_reply_wins(
            boom, delayed(0.05, {"ok": True, "bubbles": ["browser"]}))
        self.assertEqual(out["winner"], "browser")

    def test_no_winner_surfaces_browser_sorry(self):
        out = d._first_reply_wins(
            delayed(0.01, {"ok": False, "bubbles": None}),
            delayed(0.02, {"ok": False, "bubbles": ["sorry"],
                           "muse_ok": False}))
        self.assertIsNone(out["winner"])
        self.assertEqual(out["bubbles"], ["sorry"])


class TestRaceThroughProcessTextTurn(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self._orig = {name: getattr(d, name) for name in (
            "send_muse_bubbles", "muse_turn_bubbles", "_native_attempt",
            "maybe_send_new_media", "maybe_send_voice",
            "check_approval_note", "_native_race_enabled")}
        d.send_muse_bubbles = lambda cid, bubbles, mid: (
            self.sent.extend(bubbles) or list(bubbles))
        d.maybe_send_new_media = lambda *a, **k: None
        d.maybe_send_voice = lambda *a, **k: None
        d.check_approval_note = lambda *a, **k: None
        d._native_race_enabled = lambda: True

    def tearDown(self):
        for name, value in self._orig.items():
            setattr(d, name, value)

    def _nat(self, action, bubbles=None, published=True):
        return {"action": action, "bubbles": bubbles, "task_id": "t-1",
                "intake": None, "published": published, "timings": None}

    def test_race_sends_exactly_once_native_wins(self):
        d._native_attempt = lambda *a, **k: self._nat("native", ["native"])
        def browser(*a, **k):
            time.sleep(0.3)
            return ["browser"], True
        d.muse_turn_bubbles = browser
        d.process_text_turn(1, "hi", 5, 10, ["hi"], False, False, None,
                            {}, batch_offsets=[10])
        self.assertEqual(self.sent, ["native"])

    def test_race_browser_wins_native_late_discarded(self):
        def native(*a, **k):
            time.sleep(0.3)
            return self._nat("native", ["native-late"])
        d._native_attempt = native
        d.muse_turn_bubbles = lambda *a, **k: (["browser"], True)
        d.process_text_turn(1, "hi", 5, 10, ["hi"], False, False, None,
                            {}, batch_offsets=[10])
        self.assertEqual(self.sent, ["browser"])

    def test_duplicate_redelivery_sends_nothing(self):
        d._native_race_enabled = lambda: False
        d._native_attempt = lambda *a, **k: self._nat("already")
        d.muse_turn_bubbles = lambda *a, **k: (["browser"], True)
        d.process_text_turn(1, "hi", 5, 10, ["hi"], False, False, None,
                            {}, batch_offsets=[10])
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()


class TestRelayNormalizedDedup(unittest.TestCase):
    def test_markdown_variant_matches_delivered(self):
        delivered = "**Done** bro, see [the report](https://example.com/x)."
        delta = "Done bro, see the report."
        self.assertTrue(d._relay_digests(delivered) & d._relay_digests(delta))

    def test_whitespace_variant_matches(self):
        self.assertTrue(
            d._relay_digests("line one\n\nline  two")
            & d._relay_digests("line one line two"))

    def test_different_text_no_match(self):
        self.assertFalse(
            d._relay_digests("reply one") & d._relay_digests("reply two"))

    def test_suppress_stores_normalized_and_joined(self):
        state = {}
        d._suppress_relay_replies(state, ["**Hello**", "world"])
        suppress = set(state["relay_suppress"])
        self.assertTrue(suppress & d._relay_digests("Hello"))
        self.assertTrue(suppress & d._relay_digests("Hello\n\nworld"))
