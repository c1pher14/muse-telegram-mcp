"""Round 9 browser-watch drills: activity sanitize, status message
(private only, throttled, deleted at end, Open-in-Muse button),
approval note single-shot dedupe."""
import importlib.util
import os
import sys
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_TOKEN", "test")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "daemon", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "telegram-daemon.py"))
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


class FakeTG:
    def __init__(self):
        self.calls = []

    def __call__(self, method, payload=None, timeout=60):
        self.calls.append((method, dict(payload or {})))
        if method == "sendMessage":
            return {"ok": True, "result": {"message_id": 555}}
        return {"ok": True, "result": True}

    def of(self, m):
        return [p for mm, p in self.calls if mm == m]


class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.tg = FakeTG()
        self.orig = d.tg_call
        d.tg_call = self.tg
        os.environ["TG_ACTIVITY_MIN_S"] = "30"
        os.environ["TG_ACTIVITY_EDIT_S"] = "10"

    def tearDown(self):
        d.tg_call = self.orig

    def test_sanitize_strips_urls_paths_caps(self):
        out = d._sanitize_activity([
            "Browsing https://example.com/secret?x=1 now",
            "Reading /home/user/private/file.txt done",
            "x" * 300, "dup", "dup", "fourth"])
        self.assertNotIn("example.com", " ".join(out))
        self.assertNotIn("/home/user", " ".join(out))
        self.assertLessEqual(len(out), 3)
        self.assertTrue(all(len(s) <= 120 for s in out))

    def test_group_chat_no_status(self):
        s = d.ActivityStatus(-100123)
        s.update(["Searching"], elapsed_s=120)
        self.assertEqual(self.tg.calls, [])

    def test_short_turn_no_status(self):
        s = d.ActivityStatus(42)
        s.update(["Searching"], elapsed_s=10)
        self.assertEqual(self.tg.calls, [])

    def test_status_send_edit_throttle_delete(self):
        s = d.ActivityStatus(42, "https://muse.ai/thread/11111111-1111-4111-8111-111111111111")
        s.update(["Searching"], elapsed_s=40, now=1000)
        sends = self.tg.of("sendMessage")
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0]["disable_notification"])
        btn = sends[0]["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(btn["text"], "Open in Muse")
        # Same text: no edit. Changed but inside throttle: no edit.
        s.update(["Searching"], elapsed_s=40, now=1005)
        s.update(["Reading"], elapsed_s=45, now=1005)
        self.assertEqual(self.tg.of("editMessageText"), [])
        s.update(["Reading"], elapsed_s=55, now=1011)
        self.assertEqual(len(self.tg.of("editMessageText")), 1)
        s.finish()
        self.assertEqual(len(self.tg.of("deleteMessage")), 1)
        s.finish()  # idempotent
        self.assertEqual(len(self.tg.of("deleteMessage")), 1)

    def test_elapsed_only_when_no_activity(self):
        s = d.ActivityStatus(42)
        s.update([], elapsed_s=90, now=1000)
        self.assertIn("90s elapsed", self.tg.of("sendMessage")[0]["text"])

    def test_bad_thread_url_no_button(self):
        self.assertIsNone(d._open_in_claude_keyboard("https://evil.example/x"))
        self.assertIsNone(d._open_in_claude_keyboard(None))

    def test_approval_note_dedupe(self):
        orig_get = d.muse_get
        d._APPROVAL_NOTE_DEDUPE.clear()
        d.muse_get = lambda path, timeout=30: {
            "approval": "Run a command?", "buttons": ["Approve", "Deny"],
            "threadUrl": "https://muse.ai/thread/11111111-1111-4111-8111-111111111111"}
        try:
            d.check_approval_note(42)
            d.check_approval_note(42)  # turn-end re-check: no re-send
            sends = [p for p in self.tg.of("sendMessage")
                     if "approve" in p["text"].lower()]
            self.assertEqual(len(sends), 1)
            kb = sends[0]["reply_markup"]["inline_keyboard"]
            flat = [b.get("text") for row in kb for b in row]
            self.assertIn("Open in Muse", flat)
        finally:
            d.muse_get = orig_get
            d._APPROVAL_NOTE_DEDUPE.clear()


if __name__ == "__main__":
    unittest.main()
