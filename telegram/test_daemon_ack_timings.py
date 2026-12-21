"""Ack/reply timing truth (round 6).

recv->ack must measure batch arrival -> ack accepted by Telegram,
ack->reply must measure ack -> first reply bubble accepted. Legacy
rows had ts=write-time for both recv and ack (fake ~0ms delta) and
daemon_ack was emitted even when the ack send failed.
"""
import importlib.util
import json
import os
import tempfile
import time
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("BOT_USERNAME", "testbot")
os.environ.setdefault("MUSE_SHIM_URL", "http://127.0.0.1:9")

_spec = importlib.util.spec_from_file_location(
    "daemon_ack_timings",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "telegram-daemon.py"))
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)


class TimingFileCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_file = d.TIMING_FILE
        d.TIMING_FILE = os.path.join(self._tmp.name, "timings.jsonl")
        self._orig_send_reply = d.send_reply

    def tearDown(self):
        d.TIMING_FILE = self._orig_file
        d.send_reply = self._orig_send_reply
        self._tmp.cleanup()

    def rows(self):
        if not os.path.exists(d.TIMING_FILE):
            return []
        with open(d.TIMING_FILE) as fh:
            return [json.loads(ln) for ln in fh if ln.strip()]

    def stages(self):
        return [r["stage"] for r in self.rows()]


class TestTimingRow(TimingFileCase):
    def test_ts_is_event_time_not_write_time(self):
        d._timing("telegram_recv", 5, at=1000.0, chat_id=7)
        (row,) = self.rows()
        self.assertEqual(row["ts"], 1000.0)
        self.assertEqual(row["at"], 1000.0)
        self.assertGreater(row["wts"], 1000.0)
        self.assertEqual(row["chat_id"], 7)

    def test_no_at_means_now(self):
        before = time.time()
        d._timing("reply_sent", 5, chat_id=7)
        (row,) = self.rows()
        self.assertGreaterEqual(row["ts"], before)
        self.assertEqual(row["ts"], row["at"])


class TestSendAck(TimingFileCase):
    def test_ack_sent_only_after_verified_send(self):
        received = time.time() - 0.6
        seen = []

        def fake_send(chat_id, text, notify=True):
            # recv row must already exist before the send attempt.
            seen.extend(self.stages())
            return True

        d.send_reply = fake_send
        ack_at = d._send_ack(7, 5, 1, received, msg_date=int(received))
        self.assertGreater(ack_at, received)
        self.assertEqual(seen, ["telegram_recv"])
        rows = self.rows()
        self.assertEqual([r["stage"] for r in rows],
                         ["telegram_recv", "ack_sent", "daemon_ack"])
        recv, ack, alias = rows
        self.assertEqual(recv["ts"], received)
        self.assertEqual(recv["chat_id"], 7)
        self.assertIn("msg_date", recv)
        self.assertEqual(ack["ts"], ack_at)
        self.assertEqual(alias["ts"], ack_at)
        self.assertTrue(alias["sent"])
        # The gate delta is the real wait, not write-time noise.
        self.assertAlmostEqual(ack["ts"] - recv["ts"], 0.6, delta=0.2)

    def test_ack_send_failure_emits_no_ack_sent(self):
        d.send_reply = lambda *a, **k: False
        ack_at = d._send_ack(7, 5, 1, time.time() - 0.1)
        self.assertEqual(ack_at, 0.0)
        self.assertEqual(self.stages(), ["telegram_recv", "ack_failed"])
        self.assertEqual(self.rows()[1]["reason"], "send_failed")

    def test_ack_send_exception_emits_ack_failed(self):
        def boom(*a, **k):
            raise RuntimeError("network down")

        d.send_reply = boom
        ack_at = d._send_ack(7, 5, 3, time.time() - 0.1)
        self.assertEqual(ack_at, 0.0)
        self.assertEqual(self.stages(), ["telegram_recv", "ack_failed"])
        self.assertEqual(self.rows()[1]["reason"], "exception")
        self.assertEqual(self.rows()[1]["batched"], 3)


class TestReplySent(TimingFileCase):
    def setUp(self):
        super().setUp()
        self._orig = {name: getattr(d, name) for name in (
            "muse_turn_bubbles", "_native_attempt", "maybe_send_new_media",
            "maybe_send_voice", "check_approval_note",
            "_native_race_enabled")}
        d._native_race_enabled = lambda: False
        d._native_attempt = lambda *a, **k: {
            "action": "browser", "bubbles": None, "task_id": None,
            "intake": None, "published": False, "timings": None}
        d.maybe_send_new_media = lambda *a, **k: None
        d.maybe_send_voice = lambda *a, **k: None
        d.check_approval_note = lambda *a, **k: None

    def tearDown(self):
        for name, value in self._orig.items():
            setattr(d, name, value)
        super().tearDown()

    def test_reply_sent_is_first_bubble_time(self):
        d.muse_turn_bubbles = lambda *a, **k: (["one", "two"], True)
        send_times = []

        def fake_send(chat_id, text, notify=True, reply_to_message_id=None):
            send_times.append(time.time())
            time.sleep(0.05)
            return True

        d.send_reply = fake_send
        received = time.time() - 1.0
        ack_at = received + 0.4
        d.process_text_turn(7, "hi", 5, 10, ["hi"], False, False, None,
                            {}, received_at=received, ack_at=ack_at,
                            batch_offsets=[10])
        rows = {r["stage"]: r for r in self.rows()}
        self.assertIn("reply_sent", rows)
        self.assertIn("telegram_sent", rows)
        reply = rows["reply_sent"]
        self.assertEqual(reply["chat_id"], 7)
        self.assertEqual(reply["bubbles_delivered"], 2)
        self.assertEqual(reply["bubbles_total"], 2)
        self.assertFalse(reply["partial"])
        # First bubble accepted ~send_times[0], well before last bubble.
        self.assertGreaterEqual(reply["ts"], send_times[0])
        self.assertLess(reply["ts"], send_times[1])
        self.assertGreater(reply["last_sent_at"], reply["ts"])
        self.assertEqual(rows["telegram_sent"]["ts"], reply["ts"])

    def test_partial_reply_flagged(self):
        d.muse_turn_bubbles = lambda *a, **k: (["one", "two"], True)
        results = iter([True, False])
        d.send_reply = lambda *a, **k: next(results)
        d.process_text_turn(7, "hi", 5, 10, ["hi"], False, False, None,
                            {}, batch_offsets=[10])
        rows = {r["stage"]: r for r in self.rows()}
        self.assertTrue(rows["reply_sent"]["partial"])
        self.assertEqual(rows["reply_sent"]["bubbles_delivered"], 1)

    def test_no_bubble_delivered_emits_reply_failed(self):
        d.muse_turn_bubbles = lambda *a, **k: (["one"], True)
        d.send_reply = lambda *a, **k: False
        d.process_text_turn(7, "hi", 5, 10, ["hi"], False, False, None,
                            {}, batch_offsets=[10])
        self.assertEqual(self.stages(), ["reply_failed"])


class TestSendMuseBubblesSentAt(TimingFileCase):
    def test_sent_at_out_only_for_delivered(self):
        results = iter([True, False, True])
        d.send_reply = lambda *a, **k: next(results)
        sent_at = []
        delivered = d.send_muse_bubbles(7, ["a", "b", "c"], 5,
                                        sent_at_out=sent_at)
        self.assertEqual(delivered, ["a", "c"])
        self.assertEqual(len(sent_at), 2)
        self.assertLessEqual(sent_at[0], sent_at[1])


if __name__ == "__main__":
    unittest.main()
