"""Daemon offset + redelivery drills (reliability audit).

Proves: persisted offset only advances over the contiguous completed
prefix (a restart cannot lose an in-flight earlier turn), offsets
never move backwards, native already-delivered redelivery sends
nothing, and a native reply never also runs the browser turn.
"""
import importlib.util
import os
import time
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("BOT_USERNAME", "testbot")
os.environ.setdefault("MUSE_SHIM_URL", "http://127.0.0.1:9")

_spec = importlib.util.spec_from_file_location(
    "daemon", os.path.join(os.path.dirname(__file__), "telegram-daemon.py"))
daemon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(daemon)


class TestOffsets(unittest.TestCase):
    def setUp(self):
        daemon._OFFSET_DONE.clear()

    def test_contiguous_prefix_only(self):
        state = {"offset": 100}
        # Later turn completes first: offset must NOT jump over 101.
        daemon._mark_offsets_done(state, [102])
        self.assertEqual(state["offset"], 100)
        daemon._mark_offsets_done(state, [101])
        self.assertEqual(state["offset"], 102)

    def test_never_backwards(self):
        state = {"offset": 100}
        daemon._mark_offsets_done(state, [50, 99])
        self.assertEqual(state["offset"], 100)

    def test_batch_range(self):
        state = {"offset": 100}
        daemon._mark_offsets_done(state, range(101, 105))
        self.assertEqual(state["offset"], 104)


class TestRedelivery(unittest.TestCase):
    def setUp(self):
        daemon._OFFSET_DONE.clear()
        self.sent = []
        self._orig = {}
        for name in ("send_muse_bubbles", "muse_turn_bubbles",
                     "maybe_send_new_media", "maybe_send_voice",
                     "check_approval_note", "_native_attempt"):
            self._orig[name] = getattr(daemon, name)
        def _bubbles(cid, bubbles, mid, sent_at_out=None):
            if sent_at_out is not None:
                sent_at_out.extend([time.time()] * len(bubbles))
            self.sent.extend(bubbles)
            return list(bubbles)
        daemon.send_muse_bubbles = _bubbles
        daemon.maybe_send_new_media = lambda *a, **k: None
        daemon.maybe_send_voice = lambda *a, **k: None
        daemon.check_approval_note = lambda *a, **k: None

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(daemon, name, fn)

    def test_already_delivered_sends_nothing(self):
        daemon._native_attempt = lambda *a, **k: {
            "action": "already", "bubbles": None, "task_id": "t1",
            "intake": None, "published": True}
        state = {"offset": 9}
        daemon.process_text_turn(1, "hi", 5, 10, ["hi"], False, False,
                                 None, state, batch_offsets=[10])
        self.assertEqual(self.sent, [])
        self.assertEqual(state["offset"], 10)

    def test_native_reply_skips_browser(self):
        daemon._native_attempt = lambda *a, **k: {
            "action": "native", "bubbles": ["native reply"],
            "task_id": "t2", "intake": None, "published": True}
        def boom(*a, **k):
            raise AssertionError("browser turn must not run")
        daemon.muse_turn_bubbles = boom
        daemon.process_text_turn(1, "hi", 5, 10, ["hi"], False, False,
                                 None, {"offset": 9}, batch_offsets=[10])
        self.assertEqual(self.sent, ["native reply"])

    def test_browser_fallback_when_native_off(self):
        # Real _native_attempt with NATIVE_INTAKE unset -> browser path.
        daemon._native_attempt = self._orig["_native_attempt"]
        daemon.muse_turn_bubbles = lambda *a, **k: (["browser reply"], True)
        daemon.process_text_turn(1, "hi", 5, 10, ["hi"], False, False,
                                 None, {"offset": 9}, batch_offsets=[10])
        self.assertEqual(self.sent, ["browser reply"])


if __name__ == "__main__":
    unittest.main()
