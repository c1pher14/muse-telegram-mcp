"""Test the intake-silence-watch P1 extension (Issue 5/10).

Covers the daemon-silence check (fresh/stale/pending/inactive/missing),
the NATS fallback marker (young/old/absent), and the dry-run alert path.
No NATS connection, no systemd, no sends - the nats module is stubbed.
Run from the repo root:
    python3 watchdog/tests/test_intake_silence_watch.py
"""
import json
import os
import sys
import tempfile
import time
import types
import unittest

WATCH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'intake-silence-watch.py')

sys.modules['nats'] = types.ModuleType('nats')

import importlib.util
spec = importlib.util.spec_from_file_location('intake_silence_watch', WATCH)
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)


class FakeProc:
    def __init__(self, rc):
        self.returncode = rc


class TestDaemonCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = time.time()
        self.orig_run = w.subprocess.run
        w.subprocess.run = lambda *a, **k: FakeProc(0)
        self.status = os.path.join(self.tmp, "status.json")
        w.DAEMONS = {"testbot": ("telegram-daemon@testbot", self.status)}

    def tearDown(self):
        w.subprocess.run = self.orig_run

    def _write(self, **kw):
        d = {"ts": self.now, "last_poll_at": self.now - 20,
             "last_poll_ok": True, "pending_updates": 0}
        d.update(kw)
        json.dump(d, open(self.status, "w"))

    def test_fresh_active_clean(self):
        self._write()
        self.assertEqual(w.check_daemon("testbot", self.now), [])

    def test_stale_poll_flagged(self):
        self._write(last_poll_at=self.now - 400)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("400s old" in r for r in reasons), reasons)

    def test_unset_poll_fresh_status_clean(self):
        # Daemon just (re)started: last_poll_at=0 until first poll.
        # Must not report the raw epoch as the age (2026-12-15 bug).
        self._write(last_poll_at=0)
        self.assertEqual(w.check_daemon("testbot", self.now), [])

    def test_unset_poll_stale_status_flagged_with_real_age(self):
        self._write(last_poll_at=0, ts=self.now - 400)
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("not polled yet" in r and "400s" in r
                            for r in reasons), reasons)

    def test_poll_ok_false_first_seen_watches_no_alert(self):
        # One failed getUpdates retries in 5s; a single sample
        # catching last_poll_ok false is a blip, not silence.
        self._write(last_poll_ok=False)
        entry = {}
        self.assertEqual(w.check_daemon("testbot", self.now, entry), [])
        self.assertIn("daemon_poll_not_ok_since", entry)

    def test_poll_ok_false_sustained_flagged(self):
        self._write(last_poll_ok=False)
        entry = {"daemon_poll_not_ok_since": self.now - 601}
        reasons = w.check_daemon("testbot", self.now, entry)
        self.assertTrue(any("last_poll_ok" in r for r in reasons), reasons)

    def test_poll_ok_false_clears_when_ok_again(self):
        self._write(last_poll_ok=True)
        entry = {"daemon_poll_not_ok_since": self.now - 601}
        self.assertEqual(w.check_daemon("testbot", self.now, entry), [])
        self.assertNotIn("daemon_poll_not_ok_since", entry)

    def test_pending_alone_not_flagged(self):
        # pending_updates is the size of the last getUpdates batch,
        # set before inline processing - a fresh poll with pending>0
        # is a message being handled, not silence.
        self._write(pending_updates=3)
        self.assertEqual(w.check_daemon("testbot", self.now, {}), [])

    def test_inactive_fresh_poll_restart_transient_clean(self):
        w.subprocess.run = lambda *a, **k: FakeProc(3)
        self._write()
        self.assertEqual(w.check_daemon("testbot", self.now, {}), [])

    def test_inactive_stale_poll_flagged(self):
        w.subprocess.run = lambda *a, **k: FakeProc(3)
        self._write(last_poll_at=self.now - 400)
        reasons = w.check_daemon("testbot", self.now, {})
        self.assertTrue(any("not active" in r for r in reasons), reasons)

    def test_watchdog_disabled_skips_check(self):
        flag = os.path.join(self.tmp, "watchdog.disabled")
        open(flag, "w").close()
        w.subprocess.run = lambda *a, **k: FakeProc(3)
        self._write(last_poll_at=self.now - 400, last_poll_ok=False)
        entry = {"daemon_poll_not_ok_since": self.now - 601}
        self.assertEqual(w.check_daemon("testbot", self.now, entry), [])
        self.assertNotIn("daemon_poll_not_ok_since", entry)

    def test_missing_file_flagged(self):
        w.DAEMONS = {"testbot": ("telegram-daemon@testbot",
                                 os.path.join(self.tmp, "nope.json"))}
        reasons = w.check_daemon("testbot", self.now)
        self.assertTrue(any("unreadable" in r for r in reasons), reasons)


class TestFallbackMarker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.now = time.time()
        w.PENDING_DIR = self.tmp

    def _write(self, age, count=1, error="boom"):
        p = os.path.join(self.tmp, "testbot-nats-fallback.json")
        with open(p, "w") as fh:
            json.dump({"first_seen": self.now - age, "last_seen": self.now,
                       "count": count, "error": error}, fh)
        return p

    def test_young_watches_no_alert(self):
        self._write(60, count=12)
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertTrue(watching)

    def test_old_alerts_with_count_and_error(self):
        self._write(900, count=42, error="NATS connect fail: timeout")
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIn("42 failures", reason)
        self.assertIn("NATS connect fail", reason)
        self.assertTrue(watching)

    def test_unset_first_seen_uses_mtime_no_epoch_age(self):
        p = os.path.join(self.tmp, "testbot-nats-fallback.json")
        with open(p, "w") as fh:
            json.dump({"first_seen": 0, "count": 1, "error": "boom"}, fh)
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertTrue(watching)

    def test_absent_clean(self):
        reason, watching = w.check_fallback_marker("testbot", self.now)
        self.assertIsNone(reason)
        self.assertFalse(watching)


class TestDryRunAlert(unittest.TestCase):
    def _dry_run_recipients(self, signal):
        lines = []
        orig_log = w.log
        w.log = lambda *a: lines.append(" ".join(str(x) for x in a))
        try:
            self.assertTrue(
                w.send_alert("example-bot", signal, "test reason",
                             dry_run=True))
        finally:
            w.log = orig_log
        return lines

    def test_daemon_alert_overseer_only_no_self_alert(self):
        # The daemon unit lives on the server, not the bot runtime;
        # self-alerting the bot only starts an obsolete-check loop.
        lines = self._dry_run_recipients("telegram-daemon-silence")
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("would alert %s" % w.OVERSEER_ID, lines[0])

    def test_intake_alert_still_alerts_bot_itself(self):
        lines = self._dry_run_recipients("nats-intake-silence")
        self.assertEqual(len(lines), 2, lines)


class TestNatsMembershipSkip(unittest.TestCase):
    def test_push_bot_always_skipped(self):
        orig = w.PUSH_INTAKE_BOTS
        w.PUSH_INTAKE_BOTS = {"push-bot"}
        try:
            self.assertTrue(w.skip_nats_checks("push-bot", True, None))
            self.assertTrue(w.skip_nats_checks("push-bot", False, set()))
        finally:
            w.PUSH_INTAKE_BOTS = orig

    def test_missing_consumer_unlisted_skipped(self):
        self.assertTrue(
            w.skip_nats_checks("other-bot", False, {"nats-bot"}))

    def test_missing_consumer_listed_not_skipped(self):
        self.assertFalse(
            w.skip_nats_checks("nats-bot", False, {"nats-bot"}))

    def test_missing_consumer_unconfigured_not_skipped(self):
        # No membership file configured: old behavior, missing
        # consumer stays a silence signal.
        self.assertFalse(w.skip_nats_checks("any-bot", False, None))

    def test_existing_consumer_not_skipped(self):
        self.assertFalse(
            w.skip_nats_checks("other-bot", True, {"nats-bot"}))

    def test_load_membership_unconfigured_is_none(self):
        orig = w.NATS_ENABLED_FILE
        w.NATS_ENABLED_FILE = None
        try:
            self.assertIsNone(w.load_nats_enabled_bots())
        finally:
            w.NATS_ENABLED_FILE = orig

    def test_load_membership_missing_file_is_empty(self):
        orig = w.NATS_ENABLED_FILE
        w.NATS_ENABLED_FILE = "/nonexistent/nats-enabled.txt"
        try:
            self.assertEqual(w.load_nats_enabled_bots(), set())
        finally:
            w.NATS_ENABLED_FILE = orig


if __name__ == "__main__":
    unittest.main()
