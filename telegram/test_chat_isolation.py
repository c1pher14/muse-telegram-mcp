"""Chat isolation drills: DM/group/topic each own a dedicated Muse
thread; unmapped never sends ambient/main; groups never cross."""
import importlib.util
import os
import unittest

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("BOT_USERNAME", "testbot")
os.environ.setdefault("MUSE_SHIM_URL", "http://127.0.0.1:9")

_spec = importlib.util.spec_from_file_location(
    "daemon", os.path.join(os.path.dirname(__file__), "telegram-daemon.py"))
daemon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(daemon)


UUID1 = "11111111-1111-4111-8111-111111111111"
UUID2 = "22222222-2222-4222-8222-222222222222"
THREAD1 = "https://muse.ai/thread/" + UUID1
THREAD2 = "https://muse.ai/thread/" + UUID2
PLACEHOLDER = "https://muse.ai/thread/new"


def upd(chat_id, ctype="private", title=None, topic=None):
    msg = {"chat": {"id": chat_id, "type": ctype, "title": title}}
    if topic is not None:
        msg["message_thread_id"] = topic
    return {"message": msg}


class TestIsolation(unittest.TestCase):
    def test_unmapped_forces_new_thread_never_ambient(self):
        state = {}
        e = daemon._chat_thread_entry(state, 111, daemon._route_meta(upd(111)))
        self.assertTrue(e["new_thread"])
        self.assertIsNone(e["chat"])

    def test_legacy_ambient_entry_migrates_to_new_thread(self):
        state = {"chat_threads": {"111": {"new_thread": False, "chat": None}}}
        e = daemon._chat_thread_entry(state, 111)
        self.assertTrue(e["new_thread"])

    def test_groups_and_topics_separate_keys(self):
        state = {}
        a = daemon._chat_thread_entry(state, -1, daemon._route_meta(upd(-1, "supergroup", "A", 5)))
        b = daemon._chat_thread_entry(state, -1, daemon._route_meta(upd(-1, "supergroup", "A", 6)))
        c = daemon._chat_thread_entry(state, -2, daemon._route_meta(upd(-2, "group", "B")))
        a["chat"] = THREAD1
        self.assertIsNone(b["chat"])
        self.assertIsNone(c["chat"])
        self.assertEqual(set(state["chat_threads"]), {"-1:5", "-1:6", "-2"})

    def test_general_topic_is_group_itself(self):
        self.assertEqual(daemon._route_meta(upd(-1, "supergroup", "A", 1))["key"], "-1")

    def test_rename_updates_label_id_stable(self):
        state = {}
        daemon._chat_thread_entry(state, -1, daemon._route_meta(upd(-1, "group", "Old")))
        e = daemon._chat_thread_entry(state, -1, daemon._route_meta(upd(-1, "group", "New")))
        self.assertEqual(e["label"], "New")
        self.assertEqual(list(state["chat_threads"]), ["-1"])

    def test_reverse_lookup_only_mapped(self):
        state = {"chat_threads": {"111": {"chat": THREAD1 + "/", "chat_id": 111}}}
        key, entry = daemon._route_for_thread_url(state, THREAD1)
        self.assertEqual(key, "111")
        self.assertEqual(daemon._route_for_thread_url(state, "https://x/thread/main"),
                         (None, None))
        # Placeholder never reverse-maps to a chat.
        self.assertEqual(daemon._route_for_thread_url(state, PLACEHOLDER),
                         (None, None))

    def test_native_gated_off_without_isolated_proof(self):
        os.environ.pop("NATIVE_ISOLATED", None)
        out = daemon._native_attempt(111, "hi", False, False, None, 1, ["hi"], 0, 0, 1)
        self.assertEqual(out["action"], "browser")
        self.assertFalse(out["published"])

    def test_turn_reresolves_mapped_thread(self):
        # Simultaneous-group drill: worker captured ambient params before
        # provisioning finished; send-time re-resolve must target the
        # dedicated thread, and an unmapped chat must provision new.
        sent = {}
        orig_send, orig_wait = daemon.muse_send, daemon._muse_wait_loop
        daemon.muse_send = lambda prompt, new_thread=False, chat=None, files=None, state=None: \
            sent.update(new_thread=new_thread, chat=chat) or \
            {"sent": True, "threadUrl": chat or PLACEHOLDER}
        daemon._muse_wait_loop = lambda *a, **k: (["ok"], True)
        try:
            state = {"chat_threads": {"-1": {"chat": THREAD1,
                                             "new_thread": False, "chat_id": -1}}}
            daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=False, chat=None, state=state, chat_id=-1)
            self.assertEqual(sent["chat"], THREAD1)
            self.assertFalse(sent["new_thread"])
            state2 = {}
            daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=False, chat=None, state=state2, chat_id=222)
            self.assertTrue(sent["new_thread"])
            # Placeholder send-time URL is NEVER persisted as the mapping.
            self.assertIsNone(state2["chat_threads"]["222"]["chat"])
        finally:
            daemon.muse_send, daemon._muse_wait_loop = orig_send, orig_wait

    def test_placeholder_never_persisted_real_id_captured_and_reused(self):
        # Live bug 2026-12-21: send reported /thread/new, mapping stored
        # it, next turn targeted /thread/new again. Now: send placeholder
        # -> wait burst carries landed UUID -> mapping = UUID -> second
        # turn targets that same thread, no new provisioning.
        sends = []
        orig_send, orig_wait = daemon.muse_send, daemon.muse_wait
        orig_health = daemon.muse_health
        daemon.muse_health = lambda timeout=10: {"url": PLACEHOLDER}

        def fake_send(prompt, new_thread=False, chat=None, files=None, state=None):
            sends.append({"new_thread": new_thread, "chat": chat})
            return {"sent": True,
                    "threadUrl": chat or PLACEHOLDER}
        daemon.muse_send = fake_send
        daemon.muse_wait = lambda timeout_sec=20: {
            "messages": ["ok"], "threadUrl": THREAD1}
        try:
            state = {}
            bubbles, completed = daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=True, chat=None, state=state, chat_id=111)
            self.assertTrue(completed)
            self.assertEqual(state["chat_threads"]["111"]["chat"], THREAD1)
            self.assertFalse(state["chat_threads"]["111"]["new_thread"])
            # Second turn: same dedicated thread, not /thread/new again.
            daemon._muse_turn_bubbles_unlocked(
                "again", new_thread=False, chat=None, state=state, chat_id=111)
            self.assertEqual(sends[-1], {"new_thread": False, "chat": THREAD1})
            self.assertEqual(state["chat_threads"]["111"]["chat"], THREAD1)
        finally:
            daemon.muse_send, daemon.muse_wait = orig_send, orig_wait
            daemon.muse_health = orig_health

    def test_legacy_placeholder_mapping_recovers_once(self):
        # Existing bad mapping /thread/new: treated as unmapped, next
        # turn provisions once and captures the real id.
        state = {"chat_threads": {"111": {"chat": PLACEHOLDER,
                                          "new_thread": False, "chat_id": 111}}}
        e = daemon._chat_thread_entry(state, 111)
        self.assertIsNone(e["chat"])
        self.assertTrue(e["new_thread"])
        sends = []
        orig_send, orig_wait = daemon.muse_send, daemon.muse_wait
        daemon.muse_send = lambda prompt, new_thread=False, chat=None, files=None, state=None: \
            sends.append({"new_thread": new_thread, "chat": chat}) or \
            {"sent": True, "threadUrl": PLACEHOLDER}
        daemon.muse_wait = lambda timeout_sec=20: {
            "messages": ["ok"], "threadUrl": THREAD2}
        try:
            daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=False, chat=PLACEHOLDER,
                state=state, chat_id=111)
            self.assertEqual(sends[-1], {"new_thread": True, "chat": None})
            self.assertEqual(state["chat_threads"]["111"]["chat"], THREAD2)
        finally:
            daemon.muse_send, daemon.muse_wait = orig_send, orig_wait

    def test_voice_path_same_routing(self):
        # Voice worker reads the entry (legacy placeholder migrates to
        # provision-once) and goes through muse_turn_bubbles with the
        # same routing as text; transcript prompt reaches the turn.
        state = {"chat_threads": {"111": {"chat": PLACEHOLDER,
                                          "new_thread": False, "chat_id": 111}}}
        seen = {}
        orig = (daemon.transcribe_voice, daemon.muse_turn_bubbles,
                daemon.deliver_bubbles, daemon.send_reply,
                daemon.maybe_send_voice, daemon.check_approval_note,
                daemon.maybe_send_new_media, daemon.suppress_relay_reply,
                daemon._mark_offsets_done, daemon.save_state)
        daemon.transcribe_voice = lambda file_id: "hello from voice"
        daemon.muse_turn_bubbles = lambda prompt, **k: \
            seen.update(prompt=prompt, **k) or (["voice reply"], True)
        daemon.deliver_bubbles = lambda *a, **k: ["voice reply"]
        daemon.send_reply = lambda *a, **k: True
        daemon.maybe_send_voice = lambda *a, **k: None
        daemon.check_approval_note = lambda *a, **k: None
        daemon.maybe_send_new_media = lambda *a, **k: None
        daemon.suppress_relay_reply = lambda *a, **k: None
        daemon._mark_offsets_done = lambda *a, **k: None
        daemon.save_state = lambda state: None
        try:
            daemon.process_voice_turn(upd(111), 111, "file1", 7, 8, state)
            self.assertTrue(seen["new_thread"])
            self.assertIsNone(seen["chat"])
            self.assertIn("hello from voice", seen["prompt"])
        finally:
            (daemon.transcribe_voice, daemon.muse_turn_bubbles,
             daemon.deliver_bubbles, daemon.send_reply,
             daemon.maybe_send_voice, daemon.check_approval_note,
             daemon.maybe_send_new_media, daemon.suppress_relay_reply,
             daemon._mark_offsets_done, daemon.save_state) = orig

    def test_real_thread_url_validation(self):
        self.assertEqual(daemon._real_thread_url(THREAD1 + "?x=1"), THREAD1)
        self.assertIsNone(daemon._real_thread_url(PLACEHOLDER))
        self.assertIsNone(daemon._real_thread_url("https://muse.ai/"))
        self.assertIsNone(daemon._real_thread_url("Some Chat Title"))
        self.assertIsNone(daemon._real_thread_url(None))
        self.assertTrue(daemon._is_placeholder_thread_target(PLACEHOLDER))
        self.assertFalse(daemon._is_placeholder_thread_target(THREAD1))
        self.assertFalse(daemon._is_placeholder_thread_target("Title"))

    def test_wrong_thread_landing_fails_loud(self):
        orig_send = daemon.muse_send
        daemon.muse_send = lambda *a, **k: {"sent": True,
                                            "threadUrl": THREAD2}
        try:
            state = {"chat_threads": {"-1": {"chat": THREAD1,
                                             "new_thread": False}}}
            with self.assertRaises(RuntimeError):
                daemon._muse_turn_bubbles_unlocked(
                    "hi", chat=THREAD1, state=state, chat_id=-1)
        finally:
            daemon.muse_send = orig_send


if __name__ == "__main__":
    unittest.main()
