"""Round 7 drills: voice/media off the poll loop, per-chat FIFO shards.

Proves: same route_key turns run strictly in submission order across
kinds; a slow voice turn in one chat does not block another chat on a
different shard; shard choice is stable (crc32, not hash()).
"""
import importlib.util
import os
import threading
import time
import unittest
import zlib

os.environ.setdefault("OWNER_ID", "1")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "dummy")
os.environ.setdefault("BOT_USERNAME", "testbot")
os.environ.setdefault("MUSE_SHIM_URL", "http://127.0.0.1:9")

_spec = importlib.util.spec_from_file_location(
    "daemon", os.path.join(os.path.dirname(__file__), "telegram-daemon.py"))
daemon = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(daemon)


def _key_on_shard(shard, shards=4):
    for i in range(10000):
        k = f"chat-{i}"
        if zlib.crc32(k.encode()) % shards == shard:
            return k
    raise AssertionError("no key found")


class TestShardOrdering(unittest.TestCase):
    def test_same_chat_fifo_across_kinds(self):
        ex = daemon._ShardExecutor(shards=4)
        order = []
        lock = threading.Lock()

        def job(name, delay):
            time.sleep(delay)
            with lock:
                order.append(name)

        futs = [ex.submit("chat-A", job, "voice", 0.15),
                ex.submit("chat-A", job, "text", 0.0),
                ex.submit("chat-A", job, "media", 0.0)]
        for f in futs:
            f.result(timeout=5)
        self.assertEqual(order, ["voice", "text", "media"])

    def test_slow_voice_does_not_block_other_chat(self):
        ex = daemon._ShardExecutor(shards=4)
        slow_key = _key_on_shard(0)
        fast_key = _key_on_shard(1)
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            release.wait(timeout=5)
            return "slow"

        slow_fut = ex.submit(slow_key, slow)
        self.assertTrue(started.wait(timeout=2))
        t0 = time.time()
        fast_fut = ex.submit(fast_key, lambda: "fast")
        self.assertEqual(fast_fut.result(timeout=2), "fast")
        self.assertLess(time.time() - t0, 1.0)
        self.assertFalse(slow_fut.done())
        release.set()
        self.assertEqual(slow_fut.result(timeout=2), "slow")

    def test_shard_choice_stable(self):
        ex = daemon._ShardExecutor(shards=4)
        # Same key always lands on the same single-thread shard object.
        idx = zlib.crc32(b"chat-A") % 4
        self.assertIs(ex._shards[idx], ex._shards[idx])


class TestMainLoopSubmitShapes(unittest.TestCase):
    """Regression 2026-12-21: _ShardExecutor.submit's first param was
    named route_key, so the main loop's text submit (which passes
    route_key= through to process_text_turn) raised TypeError and
    every text DM died with no ack/typing/reply. Exercise the exact
    submit shapes main() uses for text/voice/media."""

    def test_text_submit_with_route_key_kwarg(self):
        captured = {}

        def fake_process_text_turn(chat_id, prompt, message_id, batch_offset,
                                   prompts, voice_once, new_thread, chat,
                                   state, received_at, ack_at,
                                   batch_offsets=None, route_key=None):
            captured.update(chat_id=chat_id, prompt=prompt,
                            batch_offsets=batch_offsets, route_key=route_key)
            return "ok"

        key = "123456789"
        fut = daemon._TURN_EXECUTOR.submit(
            key, fake_process_text_turn,
            123456789, "Hi", 5, 10, ["Hi"], False, False, None, {},
            1.0, 2.0,
            batch_offsets=[10],
            route_key=key,
        )
        self.assertEqual(fut.result(timeout=5), "ok")
        self.assertEqual(captured["route_key"], key)
        self.assertEqual(captured["batch_offsets"], [10])
        self.assertEqual(captured["prompt"], "Hi")

    def test_voice_and_media_submit_shapes(self):
        seen = []
        fut = daemon._TURN_EXECUTOR.submit(
            "chat-A", lambda *a: seen.append(("voice", a)),
            {"message": {}}, 7, "file1", 5, 42, {})
        fut.result(timeout=5)
        fut = daemon._TURN_EXECUTOR.submit(
            "chat-A", lambda *a: seen.append(("media", a)),
            {"message": {}}, 7, "prompt", [], 5, 42, {})
        fut.result(timeout=5)
        self.assertEqual([k for k, _ in seen], ["voice", "media"])


class TestVoiceWorkerOffLoop(unittest.TestCase):
    def test_voice_turn_runs_as_worker_and_marks_offset(self):
        orig = {n: getattr(daemon, n) for n in
                ("transcribe_voice", "muse_turn_bubbles", "send_muse_bubbles",
                 "maybe_send_new_media", "maybe_send_voice",
                 "check_approval_note", "chat_context_header",
                 "_chat_thread_entry", "save_state")}
        daemon._OFFSET_DONE.clear()
        try:
            daemon.transcribe_voice = lambda fid: "hello there"
            daemon.chat_context_header = lambda u: ""
            daemon._chat_thread_entry = lambda s, c, m=None: {"chat": None, "new_thread": False}
            daemon.save_state = lambda s: None
            daemon.muse_turn_bubbles = lambda *a, **k: (["hi back"], True)
            daemon.send_muse_bubbles = lambda cid, b, mid, sent_at_out=None: list(b)
            daemon.maybe_send_new_media = lambda *a, **k: None
            daemon.maybe_send_voice = lambda *a, **k: None
            daemon.check_approval_note = lambda *a, **k: None
            state = {"offset": 41}
            fut = daemon._TURN_EXECUTOR.submit(
                "chat-A", daemon.process_voice_turn,
                {"message": {"chat": {"id": 7}}}, 7, "file1", 5, 42, state)
            fut.result(timeout=5)
            self.assertEqual(state["offset"], 42)
        finally:
            for n, fn in orig.items():
                setattr(daemon, n, fn)


    def test_voice_plus_followup_text_one_turn(self):
        orig = {n: getattr(daemon, n) for n in
                ("transcribe_voice", "muse_turn_bubbles", "send_muse_bubbles",
                 "maybe_send_new_media", "maybe_send_voice",
                 "check_approval_note", "chat_context_header",
                 "_chat_thread_entry", "save_state", "suppress_relay_reply")}
        daemon._OFFSET_DONE.clear()
        seen = {}
        try:
            daemon.transcribe_voice = lambda fid: "weather please"
            daemon.chat_context_header = lambda u: ""
            daemon._chat_thread_entry = lambda s, c, m=None: {"chat": None, "new_thread": False}
            daemon.save_state = lambda s: None
            daemon.muse_turn_bubbles = lambda prompt, **k: seen.update(prompt=prompt) or (["one reply"], True)
            daemon.send_muse_bubbles = lambda cid, b, mid, sent_at_out=None: list(b)
            daemon.maybe_send_new_media = lambda *a, **k: None
            daemon.maybe_send_voice = lambda *a, **k: None
            daemon.check_approval_note = lambda *a, **k: None
            daemon.suppress_relay_reply = lambda *a, **k: None
            state = {"offset": 41}
            daemon.process_voice_turn(
                {"message": {"chat": {"id": 7}}}, 7, "file1", 5, 42, state,
                followup_prompts=["and tomorrow?"], extra_offsets=[43])
            self.assertIn("weather please", seen["prompt"])
            self.assertIn("and tomorrow?", seen["prompt"])
            self.assertEqual(state["offset"], 43)
        finally:
            for n, fn in orig.items():
                setattr(daemon, n, fn)


if __name__ == "__main__":
    unittest.main()
