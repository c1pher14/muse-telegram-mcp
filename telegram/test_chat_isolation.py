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
        a["chat"] = "https://example/thread/aaa"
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
        state = {"chat_threads": {"111": {"chat": "https://x/thread/1/", "chat_id": 111}}}
        key, entry = daemon._route_for_thread_url(state, "https://x/thread/1")
        self.assertEqual(key, "111")
        self.assertEqual(daemon._route_for_thread_url(state, "https://x/thread/main"),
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
            {"sent": True, "threadUrl": chat or "https://x/thread/new"}
        daemon._muse_wait_loop = lambda *a, **k: (["ok"], True)
        try:
            state = {"chat_threads": {"-1": {"chat": "https://x/thread/g1",
                                             "new_thread": False, "chat_id": -1}}}
            daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=False, chat=None, state=state, chat_id=-1)
            self.assertEqual(sent["chat"], "https://x/thread/g1")
            self.assertFalse(sent["new_thread"])
            state2 = {}
            daemon._muse_turn_bubbles_unlocked(
                "hi", new_thread=False, chat=None, state=state2, chat_id=222)
            self.assertTrue(sent["new_thread"])
            self.assertEqual(state2["chat_threads"]["222"]["chat"],
                             "https://x/thread/new")
        finally:
            daemon.muse_send, daemon._muse_wait_loop = orig_send, orig_wait

    def test_wrong_thread_landing_fails_loud(self):
        orig_send = daemon.muse_send
        daemon.muse_send = lambda *a, **k: {"sent": True,
                                            "threadUrl": "https://x/thread/other"}
        try:
            state = {"chat_threads": {"-1": {"chat": "https://x/thread/g1",
                                             "new_thread": False}}}
            with self.assertRaises(RuntimeError):
                daemon._muse_turn_bubbles_unlocked(
                    "hi", chat="https://x/thread/g1", state=state, chat_id=-1)
        finally:
            daemon.muse_send = orig_send


if __name__ == "__main__":
    unittest.main()
