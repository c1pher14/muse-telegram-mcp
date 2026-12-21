"""Tests for the shim_decide always-allow store + Always fallback.

Covers the 2026-12-01 root cause: Muse's scheduled-task review dialog
offers ONLY "Allow once" / "Deny" — no "Always allow" button — so an
Always tap failed with nobutton and decided nothing. The fix records
the owner's Always intent (scoped by bot + card signature + task names
+ permission cores) and auto-decides later identical approvals.

Runs against a temp ALWAYS_ALLOW_DIR (never the live store).
Dummy values only: TEST-NET-1 host 192.0.2.10, fake task names.
Run: python3 test_always_allow.py
"""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import shim_decide as s

# Realistic nobutton detail for the scheduled-task review card (host and
# task name are dummies; the shape is what a live probe returned).
DETAIL_TASKS = (
    "no matching always-allow button on the approval card (buttons: "
    "Bot wants to look up information online. This is for the scheduled "
    "task \"Event Hook:a2a Intake\". See details, Allow once, Deny, Review, "
    "Main chat, Channels, Allow Bot to connect to 192.0.2.10 over SSH for "
    "Event Hook:a2a Intake? Bot wants to connect to a remote server. This "
    "is for the scheduled task \"Event Hook:a2a Intake\"., Allow Bot to "
    "connect to 192.0.2.10 over SSH for Event Hook:a2a Intake? Bot wants "
    "to look up information online. This is for the scheduled task "
    "\"Event Hook:a2a Intake\"., SSH connection to 192.0.2.10 Bot wants to "
    "connect to a remote server. This is for the scheduled task "
    "\"Event Hook:a2a Intake\". Show approval details Allowed once); "
    "the card was left untouched"
)
DETAIL_NO_ONCE = (
    "no matching always-allow button on the approval card (buttons: "
    "See details, Deny, Review); the card was left untouched"
)
DETAIL_NORMAL = (
    "no matching always-allow button on the approval card (buttons: "
    "Allow once, Deny); the card was left untouched"
)

CARD_TASKS = "25 tasks need review\n\nReview"
CARD_TASKS_8 = "8 tasks need review\n\nReview"
CARD_UPLOAD = "Allow Bot to upload this file and create a public link?"


class TestSignature(unittest.TestCase):
    def test_count_stripped(self):
        self.assertEqual(s.approval_signature(CARD_TASKS), "tasks need review")
        self.assertEqual(s.approval_signature(CARD_TASKS_8), "tasks need review")

    def test_other_text_kept(self):
        sig = s.approval_signature(CARD_UPLOAD)
        self.assertIn("upload", sig)
        self.assertNotEqual(sig, "tasks need review")


class TestParse(unittest.TestCase):
    def test_task_and_cores(self):
        tasks, cores = s.parse_review_labels(DETAIL_TASKS)
        self.assertEqual(tasks, {"Event Hook:a2a Intake"})
        self.assertEqual(
            cores,
            {"allow bot to connect to 192.0.2.10 over ssh for "
             "event hook:a2a intake?"},
        )

    def test_task_name_curly_quotes(self):
        # Live Muse labels quote the task name with TYPOGRAPHIC quotes
        # (\u201c \u201d), not ASCII ones — the parser must accept both.
        detail = DETAIL_TASKS.replace(
            '"Event Hook:a2a Intake"', "\u201cEvent Hook:a2a Intake\u201d")
        tasks, _cores = s.parse_review_labels(detail)
        self.assertEqual(tasks, {"Event Hook:a2a Intake"})

    def test_normal_card_empty(self):
        tasks, cores = s.parse_review_labels(DETAIL_NORMAL)
        self.assertEqual(tasks, set())
        self.assertEqual(cores, set())

    def test_labels_have_once(self):
        self.assertTrue(s.labels_have_once(DETAIL_TASKS))
        self.assertTrue(s.labels_have_once(DETAIL_NORMAL))
        self.assertFalse(s.labels_have_once(DETAIL_NO_ONCE))
        self.assertFalse(s.labels_have_once(""))


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = s.ALWAYS_ALLOW_DIR
        s.ALWAYS_ALLOW_DIR = os.path.join(self.tmp.name, "always-allow")

    def tearDown(self):
        s.ALWAYS_ALLOW_DIR = self._orig
        self.tmp.cleanup()

    def test_tasks_match_despite_count_change(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        rec = s.find_always("example-bot", CARD_TASKS_8, DETAIL_TASKS)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["tasks"], ["Event Hook:a2a Intake"])

    def test_different_task_no_match(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        other = DETAIL_TASKS.replace("Event Hook:a2a Intake",
                                     "Project Alpha nightly sync")
        self.assertIsNone(s.find_always("example-bot", CARD_TASKS, other))

    def test_legacy_record_without_task_still_matches_via_cores(self):
        # Records stored before the task name parsed (live labels use
        # curly quotes) carry tasks=[] but the same cores. A later
        # approval for that task — now parsing its name — must still
        # match: the cores name the task, so scope is preserved.
        import hashlib as _hashlib
        import json as _json
        cores = ["allow bot to connect to 192.0.2.10 over ssh for "
                 "event hook:a2a intake?"]
        key = _hashlib.sha256(_json.dumps(
            ["example-bot", "tasks need review", [], cores],
            sort_keys=True).encode()).hexdigest()[:32]
        rec = {"bot": "example-bot", "sig": "tasks need review", "tasks": [],
               "cores": cores, "card_text": CARD_TASKS,
               "at": "2026-12-01T00:00:00Z", "by_user_id": 111111111,
               "source": "test"}
        os.makedirs(s.ALWAYS_ALLOW_DIR, exist_ok=True)
        with open(os.path.join(s.ALWAYS_ALLOW_DIR, key + ".json"),
                  "w") as fh:
            _json.dump(rec, fh)
        self.assertIsNotNone(s.find_always("example-bot", CARD_TASKS_8, DETAIL_TASKS))

    def test_scopeless_approval_never_matches_task_record(self):
        # An approval whose detail parses to nothing must not match a
        # task record on the card signature alone.
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        self.assertIsNone(s.find_always("example-bot", CARD_TASKS, ""))

    def test_new_permission_no_match(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        extra = DETAIL_TASKS.replace(
            "the card was left untouched",
            "Allow Bot to update Project Alpha job 123? Bot wants to change "
            "a record. This is for the scheduled task "
            "\"Event Hook:a2a Intake\".; the card was left untouched")
        self.assertIsNone(s.find_always("example-bot", CARD_TASKS, extra))

    def test_different_bot_no_match(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        self.assertIsNone(s.find_always("other-bot", CARD_TASKS, DETAIL_TASKS))

    def test_normal_card_exact_text(self):
        s.record_always("other-bot", CARD_UPLOAD, "", 111111111, "test")
        self.assertIsNotNone(s.find_always("other-bot", CARD_UPLOAD, ""))
        self.assertIsNone(
            s.find_always("other-bot", CARD_UPLOAD + " something else", ""))


class FakeDecide:
    """decide_fn stub: scripted (ok, kind, detail) per call."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, approve, always):
        self.calls.append((approve, always))
        if not self.script:
            return False, s.ERROR, "script exhausted"
        return self.script.pop(0)


class TestDecideUserAlways(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = s.ALWAYS_ALLOW_DIR
        s.ALWAYS_ALLOW_DIR = os.path.join(self.tmp.name, "always-allow")

    def tearDown(self):
        s.ALWAYS_ALLOW_DIR = self._orig
        self.tmp.cleanup()

    def test_real_always_button(self):
        fn = FakeDecide([(True, s.OK, "")])
        ok, kind, _d, info = s.decide_user_always(
            "example-bot", CARD_UPLOAD, fn, 111111111, "test")
        self.assertTrue(ok)
        self.assertFalse(info["fallback_once"])
        self.assertEqual(fn.calls, [(True, True)])
        self.assertIsNotNone(s.find_always("example-bot", CARD_UPLOAD, ""))

    def test_fallback_records_and_decides_once(self):
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_TASKS),
                         (True, s.OK, "")])
        ok, kind, _d, info = s.decide_user_always(
            "example-bot", CARD_TASKS, fn, 111111111, "test")
        self.assertTrue(ok)
        self.assertTrue(info["fallback_once"])
        self.assertEqual(info["task"], "Event Hook:a2a Intake")
        self.assertIn("always-allow", info["note"])
        self.assertEqual(fn.calls, [(True, True), (True, False)])
        # The tap stored the intent: a repeat matches.
        self.assertIsNotNone(s.find_always("example-bot", CARD_TASKS_8, DETAIL_TASKS))

    def test_nobutton_without_once_is_not_stored(self):
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_NO_ONCE)])
        ok, kind, _d, info = s.decide_user_always(
            "example-bot", CARD_TASKS, fn, 111111111, "test")
        self.assertFalse(ok)
        self.assertEqual(kind, s.NOBUTTON)
        self.assertEqual(fn.calls, [(True, True)])
        self.assertFalse(s.has_always_records("example-bot"))

    def test_expired_passes_through(self):
        fn = FakeDecide([(False, s.EXPIRED, "no approval card on the page")])
        ok, kind, _d, _info = s.decide_user_always(
            "example-bot", CARD_TASKS, fn, 111111111, "test")
        self.assertFalse(ok)
        self.assertEqual(kind, s.EXPIRED)


class TestMaybeAutoApprove(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = s.ALWAYS_ALLOW_DIR
        s.ALWAYS_ALLOW_DIR = os.path.join(self.tmp.name, "always-allow")

    def tearDown(self):
        s.ALWAYS_ALLOW_DIR = self._orig
        self.tmp.cleanup()

    def test_no_store_no_probe(self):
        fn = FakeDecide([])
        decided, _k, _d, info = s.maybe_auto_approve("example-bot", CARD_TASKS, fn)
        self.assertFalse(decided)
        self.assertEqual(info["reason"], "no-store")
        self.assertEqual(fn.calls, [])

    def test_match_auto_decides_once(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_TASKS),
                         (True, s.OK, "")])
        decided, _k, _d, info = s.maybe_auto_approve("example-bot", CARD_TASKS_8, fn, extra_labels=DETAIL_TASKS)
        self.assertTrue(decided)
        self.assertTrue(info["fallback_once"])
        self.assertEqual(fn.calls, [(True, True), (True, False)])


    def test_concurrent_auto_approve_serialized(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        active = {"now": 0, "max": 0}
        lock = threading.Lock()
        def decide_fn(always, probe):
            with lock:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return (True, s.OK, "")
        threads = [threading.Thread(
            target=s.maybe_auto_approve,
            args=("example-bot", CARD_TASKS, decide_fn, DETAIL_TASKS)) for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(active["max"], 1)


    def test_unmatched_card_with_always_button_never_probed(self):
        # Seed an unrelated record; card has an Always button (decide
        # would succeed) but matches nothing: decide must not be called.
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        fn = FakeDecide([(True, s.OK, "")])
        other = DETAIL_TASKS.replace("Event Hook:a2a Intake",
                                     "Project Alpha nightly sync")
        decided, _k, _d, info = s.maybe_auto_approve(
            "example-bot", CARD_TASKS, fn, extra_labels=other)
        self.assertFalse(decided)
        self.assertEqual(info["reason"], "no-match")
        self.assertEqual(fn.calls, [])

    def test_no_match_prompts_instead(self):
        s.record_always("example-bot", CARD_TASKS, DETAIL_TASKS, 111111111, "test")
        other = DETAIL_TASKS.replace("Event Hook:a2a Intake",
                                     "Project Alpha nightly sync")
        fn = FakeDecide([(False, s.NOBUTTON, other)])
        decided, kind, _d, info = s.maybe_auto_approve(
            "example-bot", CARD_TASKS, fn, extra_labels=other)
        self.assertFalse(decided)
        self.assertEqual(kind, s.NOBUTTON)
        # No probe at all without a pre-match: the always probe IS a
        # decide when the card has an Always button.
        self.assertEqual(fn.calls, [])


# Coreless follow-up (2026-12-01): the merged driver stopped reporting the
# stack permission row, so the live 409 detail parsed to
# (tasks={Event Hook:a2a Intake}, cores={}) and the stored cores-full
# record could not match — the queue stalled at 25 with a blocked DM
# at 15:55 while the other bot drained. Empty cores mean "the rendering hid the
# permissions", not "no permissions".
DETAIL_CORELESS = (
    "no matching always-allow button on the approval card (buttons: "
    "Bot wants to contact a remote server. This is for the scheduled "
    "task \u201cEvent Hook:a2a Intake\u201d.\n"
    "See details, Allow once, Deny, Review); the card was left untouched"
)
DETAIL_CORELESS_OTHER_TASK = DETAIL_CORELESS.replace(
    "Event Hook:a2a Intake", "Project Alpha nightly sync")
CORE_EXAMPLE_BOT_SSH = ("allow bot to connect to 192.0.2.10 over ssh for "
                  "event hook:a2a intake?")


class TestExampleBotCorelessMatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig = s.ALWAYS_ALLOW_DIR
        s.ALWAYS_ALLOW_DIR = os.path.join(self.tmp.name, "always-allow")

    def tearDown(self):
        s.ALWAYS_ALLOW_DIR = self._orig
        self.tmp.cleanup()

    def _record_cores_only(self, bot="example-bot"):
        # The live 15:30 record: tasks=[] (name had not parsed
        # yet), cores=[ssh core naming the task].
        import hashlib as _hashlib
        import json as _json
        cores = [CORE_EXAMPLE_BOT_SSH]
        key = _hashlib.sha256(_json.dumps(
            [bot, "tasks need review", [], cores],
            sort_keys=True).encode()).hexdigest()[:32]
        rec = {"bot": bot, "sig": "tasks need review", "tasks": [],
               "cores": cores, "card_text": CARD_TASKS,
               "at": "2026-12-01T00:00:00Z", "by_user_id": 111111111,
               "source": "test"}
        os.makedirs(s.ALWAYS_ALLOW_DIR, exist_ok=True)
        with open(os.path.join(s.ALWAYS_ALLOW_DIR, key + ".json"),
                  "w") as fh:
            _json.dump(rec, fh)

    def test_coreless_current_matches_task_naming_record(self):
        # The exact 15:55 stall: coreless detail + cores-full record
        # whose core names the task. Must match now.
        self._record_cores_only()
        tasks, cores = s.parse_review_labels(DETAIL_CORELESS)
        self.assertEqual(tasks, {"Event Hook:a2a Intake"})
        self.assertEqual(cores, set())
        self.assertIsNotNone(
            s.find_always("example-bot", CARD_TASKS, DETAIL_CORELESS))

    def test_coreless_current_other_task_no_match(self):
        self._record_cores_only()
        self.assertIsNone(s.find_always(
            "example-bot", CARD_TASKS, DETAIL_CORELESS_OTHER_TASK))

    def test_coreless_record_never_covers_visible_cores(self):
        # A record stored blind (tasks=[Intake], cores=[]) must NOT
        # match a later approval that DOES show a permission core —
        # the blind record cannot vouch for a visible permission.
        s.record_always("example-bot", CARD_TASKS, DETAIL_CORELESS,
                        111111111, "test")
        recs = s.list_always("example-bot")
        self.assertEqual(recs[0]["tasks"], ["Event Hook:a2a Intake"])
        self.assertEqual(recs[0]["cores"], [])
        self.assertIsNone(s.find_always(
            "example-bot", CARD_TASKS, DETAIL_TASKS))

    def test_extra_labels_restore_cores_for_match(self):
        # The details probe text carries the permission row the button
        # list hid: merged labels parse to cores, and the cores-full
        # record matches on the subset rule.
        self._record_cores_only()
        extra = ("Bot wants to contact a remote server.\n"
                 "Allow Bot to connect to 192.0.2.10 over SSH for "
                 "Event Hook:a2a Intake?")
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_CORELESS),
                         (True, s.OK, "")])
        decided, _k, _d, info = s.maybe_auto_approve(
            "example-bot", CARD_TASKS, fn, extra)
        self.assertTrue(decided)
        self.assertEqual(info["task"], "Event Hook:a2a Intake")

    def test_no_match_info_carries_parsed_scope(self):
        self._record_cores_only()
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_CORELESS_OTHER_TASK)])
        decided, _k, _d, info = s.maybe_auto_approve(
            "example-bot", CARD_TASKS, fn,
            extra_labels=DETAIL_CORELESS_OTHER_TASK)
        self.assertFalse(decided)
        self.assertEqual(info["reason"], "no-match")
        self.assertEqual(fn.calls, [])
        self.assertEqual(info["parsed_tasks"], ["Project Alpha nightly sync"])
        self.assertEqual(info["parsed_cores"], [])

    def test_fallback_record_scoped_by_extra_labels(self):
        # An Always tap whose 409 detail is coreless but whose probed
        # details carry the core stores the core in the record.
        fn = FakeDecide([(False, s.NOBUTTON, DETAIL_CORELESS),
                         (True, s.OK, "")])
        extra = ("Allow Bot to connect to 192.0.2.10 over SSH for "
                 "Event Hook:a2a Intake?")
        ok, _k, _d, info = s.decide_user_always(
            "example-bot", CARD_TASKS, fn, 111111111, "test", extra)
        self.assertTrue(ok)
        recs = s.list_always("example-bot")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["cores"], [CORE_EXAMPLE_BOT_SSH])


if __name__ == "__main__":
    unittest.main()
