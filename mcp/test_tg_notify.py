"""Reply-ready notify: once per stream, explicit notification, kill-switch."""
import os
import sys
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("OWNER_ID", "111111111")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_stream as s


def make_stream():
    return {"bot": "example-bot", "user_id": 111111111, "done": False,
            "error": None, "finished_at": None, "lock": threading.Lock()}


class FakeResp:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return b'{"ok": true}' 


class TestNotify(unittest.TestCase):
    def test_notify_once_per_stream(self):
        stream = make_stream()
        calls = []
        with patch.object(s, "_read_bot_token", return_value="tok"), \
             patch.object(s.urllib.request, "urlopen",
                          lambda req, timeout=0: calls.append(req) or FakeResp()):
            self.assertTrue(s._notify_reply_ready(stream))
            self.assertFalse(s._notify_reply_ready(stream))
        self.assertEqual(len(calls), 1)
        body = calls[0].data.decode()
        self.assertIn('"disable_notification": false', body)
        self.assertNotIn("Reply ready in the Mini App.\"", body.replace(
            "Reply ready in the Mini App.", "x", 1))

    def test_kill_switch(self):
        stream = make_stream()
        with patch.dict(os.environ, {"TG_NOTIFY_ON_DONE": "0"}):
            self.assertFalse(s._notify_reply_ready(stream))

    def test_finish_notifies_once_including_error(self):
        stream = make_stream()
        with patch.object(s, "_notify_reply_ready") as notify:
            s._finish_stream(stream)
            s._finish_stream(stream)
            import time; time.sleep(0.1)
            self.assertEqual(notify.call_count, 1)
        stream2 = make_stream()
        with patch.object(s, "_notify_reply_ready") as notify:
            s._finish_stream(stream2, error="boom")
            import time; time.sleep(0.1)
            self.assertEqual(notify.call_count, 1)


    def test_failed_notify_can_retry(self):
        stream = make_stream()
        calls = []
        def flaky(req, timeout=0):
            calls.append(req)
            if len(calls) == 1:
                raise OSError("down")
            return FakeResp()
        with patch.object(s, "_read_bot_token", return_value="tok"), \
             patch.object(s.urllib.request, "urlopen", flaky):
            self.assertFalse(s._notify_reply_ready(stream))
            self.assertTrue(s._notify_reply_ready(stream))
            self.assertFalse(s._notify_reply_ready(stream))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
