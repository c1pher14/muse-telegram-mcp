"""Round 8 streaming drills (A+): stable-prefix holdback, monotonic
freeze, per-bubble messages, edit coalescing/429, final exactly-once."""
import importlib.util
import os
import sys
import time
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_TOKEN", "test")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "daemon", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "telegram-daemon.py"))
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)

LONG = ("alpha beta gamma delta epsilon zeta eta theta iota kappa "
        "lambda mu nu xi omicron pi rho sigma tau upsilon phi chi psi "
        "omega one two three four five six seven eight nine ten eleven "
        "twelve thirteen fourteen fifteen sixteen seventeen eighteen")


class FakeTG:
    def __init__(self):
        self.calls = []
        self.next_id = 100
        self.fail_edit_once_429 = False

    def __call__(self, method, payload=None, timeout=60):
        self.calls.append((method, dict(payload or {})))
        if method == "sendMessage":
            self.next_id += 1
            return {"ok": True, "result": {"message_id": self.next_id}}
        if method == "editMessageText" and self.fail_edit_once_429:
            self.fail_edit_once_429 = False
            raise RuntimeError("Too Many Requests: retry_after: 1")
        return {"ok": True, "result": True}

    def sends(self):
        return [p for m, p in self.calls if m == "sendMessage"]

    def edits(self):
        return [p for m, p in self.calls if m == "editMessageText"]


class StreamingTest(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTG()
        self.orig = d.tg_call
        d.tg_call = self.tg
        os.environ["TG_STREAM_MIN_S"] = "0"
        os.environ["TG_STREAM_MIN_CHARS"] = "40"
        os.environ["TG_STREAM_EDIT_INTERVAL_S"] = "0"

    def tearDown(self):
        d.tg_call = self.orig

    def streamer(self):
        return d.StreamedReply(42, reply_to_message_id=7)

    def test_stable_shown_holdback(self):
        prev = LONG + " partial tail"
        cur = LONG + " partial tail grows more here"
        shown = d._stable_shown(prev, cur)
        self.assertTrue(LONG.startswith(shown) or shown.startswith("alpha"))
        self.assertLess(len(shown), len(prev))
        self.assertEqual(d._stable_shown("abc", "xyz"), "")

    def test_short_turn_no_stream(self):  # D11
        os.environ["TG_STREAM_MIN_S"] = "8"
        s = self.streamer()
        s.observe([LONG], elapsed_s=2)
        s.observe([LONG + " more"], elapsed_s=3)
        self.assertFalse(s.has_messages())
        delivered = s.finalize([LONG + " more"])
        self.assertEqual(delivered, [LONG + " more"])
        self.assertEqual(len(self.tg.sends()), 1)
        self.assertFalse(self.tg.sends()[0]["disable_notification"])

    def test_stream_then_final_exactly_once(self):
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " and then some more text follows here ok"],
                  elapsed_s=12)
        self.assertTrue(s.has_messages())
        self.assertEqual(len(self.tg.sends()), 1)
        self.assertFalse(self.tg.sends()[0]["disable_notification"])
        final = LONG + " and then some more text follows here ok FINAL"
        delivered = s.finalize([final])
        self.assertEqual(delivered, [final])
        self.assertEqual(len(self.tg.sends()), 1)  # no second copy
        self.assertEqual(self.tg.edits()[-1]["text"], final)

    def test_nonmonotonic_freeze_then_final_overwrite(self):  # D2
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " growing growing growing growing"], elapsed_s=12)
        shown_before = s.msgs[0]["shown"]
        # Rewrite diverges: display must freeze, never edit sideways.
        s.observe(["totally different answer " + LONG], elapsed_s=14)
        s.observe(["totally different answer " + LONG + " more"],
                  elapsed_s=16)
        s.flush()
        self.assertEqual(s.msgs[0]["shown"], shown_before)
        final = "totally different answer " + LONG + " more FINAL"
        s.finalize([final])
        self.assertEqual(self.tg.edits()[-1]["text"], final)

    def test_bubble_transition(self):  # D1
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " tail tail tail tail"], elapsed_s=12)
        s.observe([LONG + " FINAL1", LONG], elapsed_s=14)
        s.observe([LONG + " FINAL1", LONG + " tail tail tail tail"],
                  elapsed_s=16)
        s.flush()
        self.assertEqual(len(self.tg.sends()), 2)
        self.assertTrue(self.tg.sends()[1]["disable_notification"])
        delivered = s.finalize([LONG + " FINAL1", LONG + " done"])
        self.assertEqual(len(delivered), 2)
        self.assertEqual(len(self.tg.sends()), 2)

    def test_approval_pauses(self):  # D6 (pause half)
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " growing growing growing growing"],
                  elapsed_s=12, needs_approval=True)
        self.assertFalse(s.has_messages())

    def test_429_edit_retries(self):  # D5
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " growing growing growing growing"], elapsed_s=12)
        self.tg.fail_edit_once_429 = True
        s.observe([LONG + " growing growing growing growing and more and more and even more text here plus a whole lot more following text"],
                  elapsed_s=14)
        s.observe([LONG + " growing growing growing growing and more and more and even more text here plus a whole lot more following text and still more after that point"],
                  elapsed_s=16)
        s.flush(timeout=10)
        time.sleep(1.2)
        s.flush(timeout=10)
        self.assertTrue(self.tg.edits())

    def test_overflow_final(self):  # D8
        s = self.streamer()
        big = (LONG + " ") * 40
        s.observe([big], elapsed_s=10)
        s.observe([big + "more " * 50], elapsed_s=12)
        final = big + "END" * 100
        delivered = s.finalize([final])
        self.assertEqual(delivered, [final])
        self.assertLessEqual(len(self.tg.edits()[-1]["text"]), 4000)
        # Continuation chunks sent silent.
        self.assertTrue(all(p["disable_notification"]
                            for p in self.tg.sends()[1:]))

    def test_vanished_bubble_deleted(self):  # D9
        s = self.streamer()
        s.observe([LONG], elapsed_s=10)
        s.observe([LONG + " tail tail tail tail"], elapsed_s=12)
        s.observe([LONG + " F1", LONG], elapsed_s=14)
        s.observe([LONG + " F1", LONG + " tail tail tail tail"],
                  elapsed_s=16)
        s.finalize([LONG + " F1"])
        deletes = [p for m, p in self.tg.calls if m == "deleteMessage"]
        self.assertEqual(len(deletes), 1)


if __name__ == "__main__":
    unittest.main()
