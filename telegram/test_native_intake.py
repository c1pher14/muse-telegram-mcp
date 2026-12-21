import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import native_intake
from native_intake import NativeConfig, NativeIntake, task_id_for


class FakeProc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def send_shape(task=None, signed=True, trust_verified=True, trust_chain_ok=True):
    """Build a realistic send stdout object (result.task.history)."""
    if task is None:
        task = {
            "id": "t-1",
            "status": "working",
            "history": [
                {
                    "from": "native-intake",
                    "signed": signed,
                    "trust_verified": trust_verified,
                    "trust_chain_ok": trust_chain_ok,
                }
            ],
        }
    return {"jsonrpc": "2.0", "result": {"task": task}, "signed": True}


def get_shape(task=None):
    """Build a realistic get stdout object (result.task)."""
    if task is None:
        task = {
            "id": "t-1",
            "status": "completed",
            "history": [
                {"from": "target-bot", "payload": {"result": "reply text"}},
            ],
        }
    return {"jsonrpc": "2.0", "result": {"task": task}}


class TestNativeIntake(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.tmpdir, "state.json")
        self.log_file = os.path.join(self.tmpdir, "log.jsonl")
        self.cfg = NativeConfig(
            native_intake=True,
            target_bot="target-bot",
            timeout_s=5,
            poll_s=1,
            a2a_client="/fake/client.py",
            a2a_url="https://a2a.example",
            key_file="/fake/key",
            secret_file="/fake/secret",
            trust_key_file="/fake/trust",
            state_file=self.state_file,
            log_file=self.log_file,
        )

    def _make_intake(self, runner, clock=None, sleep=None):
        if clock is None:
            clock = lambda: 1000.0
        if sleep is None:
            sleep = lambda x: None
        return NativeIntake(self.cfg, runner=runner, clock=clock, sleep=sleep)

    def test_task_id_format_negative_chat(self):
        tid = task_id_for("my-bot", -100123, 42)
        self.assertEqual(tid, "tg-my-bot--100123-42")
        # bot "B OT!" -> "B-OT-", chat -5, update "upd#1" -> "upd-1"
        tid2 = task_id_for("B OT!", -5, "upd#1")
        self.assertEqual(tid2, "tg-B-OT---5-upd-1")

    def test_publish_success(self):
        calls = []
        def runner(cmd, **kwargs):
            calls.append(cmd)
            return FakeProc(0, json.dumps(send_shape()))
        intake = self._make_intake(runner)
        self.assertTrue(intake.publish("t-1", "hello"))
        self.assertEqual(calls[0][0], sys.executable)
        self.assertIn("send", calls[0])
        self.assertIn("--task", calls[0])
        self.assertIn("t-1", calls[0])

    def test_publish_failure_nonzero_rc(self):
        def runner(cmd, **kwargs):
            return FakeProc(1, "")
        intake = self._make_intake(runner)
        self.assertFalse(intake.publish("t-1", "hello"))

    def test_publish_stamp_false(self):
        stdout = json.dumps(send_shape(signed=False))
        def runner(cmd, **kwargs):
            return FakeProc(0, stdout)
        intake = self._make_intake(runner)
        self.assertFalse(intake.publish("t-1", "hello"))

    def test_publish_trailing_stamps_line(self):
        stdout = json.dumps(send_shape()) + "\nstamps: {\"abc\":true}\n"
        def runner(cmd, **kwargs):
            return FakeProc(0, stdout)
        intake = self._make_intake(runner)
        self.assertTrue(intake.publish("t-1", "hello"))

    def test_native_reply_happy_path_marks_delivered(self):
        task_obj = {
            "id": "t-1",
            "status": "completed",
            "history": [
                {"from": "target-bot", "payload": {"result": "hi there"}},
            ],
        }
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(get_shape(task_obj)))
        typing_calls = []
        def typing_cb():
            typing_calls.append(True)
        clock = lambda: 1000.0
        sleep = lambda x: None
        intake = self._make_intake(runner, clock=clock, sleep=sleep)
        result = intake.run("t-1", "prompt", typing_cb=typing_cb, recv_at=1.0, ack_at=2.0)
        self.assertEqual(result["path"], "native")
        self.assertEqual(result["reply"], "hi there")
        self.assertEqual(result["reason"], "native-reply")
        self.assertTrue(intake.was_delivered("t-1"))
        # Completed before any claim was observed: no typing ever fired.
        self.assertEqual(len(typing_calls), 0)

    def test_already_delivered_does_not_publish(self):
        published = []
        def runner(cmd, **kwargs):
            published.append(cmd)
            return FakeProc(0, json.dumps(send_shape()))
        intake = self._make_intake(runner)
        intake.mark_delivered("t-1", "native")
        result = intake.run("t-1", "prompt")
        self.assertEqual(result["path"], "fallback")
        self.assertEqual(result["reason"], "already-delivered")
        self.assertEqual(published, [])

    def test_timeout_falls_back(self):
        clock_state = {"t": 1000.0}
        def clock():
            return clock_state["t"]
        def sleep(x):
            clock_state["t"] += x
        def runner(cmd, **kwargs):
            task = {"id": "t-1", "status": "working", "history": []}
            return FakeProc(0, json.dumps(get_shape(task)))
        intake = self._make_intake(runner, clock=clock, sleep=sleep)
        result = intake.run("t-1", "prompt")
        self.assertEqual(result["path"], "fallback")
        self.assertEqual(result["reason"], "timeout")

    def test_failed_state_falls_back(self):
        task_obj = {"id": "t-1", "status": "failed", "history": []}
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(get_shape(task_obj)))
        intake = self._make_intake(runner)
        result = intake.run("t-1", "prompt")
        self.assertEqual(result["path"], "fallback")
        self.assertEqual(result["reason"], "native-failed")

    def test_canceled_state_falls_back(self):
        task_obj = {"id": "t-1", "status": "canceled", "history": []}
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(get_shape(task_obj)))
        intake = self._make_intake(runner)
        result = intake.run("t-1", "prompt")
        self.assertEqual(result["path"], "fallback")
        self.assertEqual(result["reason"], "native-canceled")

    def test_check_late_finds_reply(self):
        task_obj = {
            "id": "t-1",
            "status": "completed",
            "history": [{"from": "target-bot", "payload": {"result": "late reply"}}],
        }
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(get_shape(task_obj)))
        intake = self._make_intake(runner)
        self.assertEqual(intake.check_late("t-1"), "late reply")
        intake.mark_delivered("t-1", "native")
        self.assertTrue(intake.was_delivered("t-1"))

    def test_build_prompt_contains_prompt_and_result(self):
        out = NativeIntake.build_prompt("HEADER", "USER PROMPT")
        self.assertIn("HEADER", out)
        self.assertIn("USER PROMPT", out)
        self.assertIn("payload.result", out)

    def test_instrumentation_line_written(self):
        task_obj = {
            "id": "t-1",
            "status": "completed",
            "history": [{"from": "target-bot", "payload": {"result": "ok"}}],
        }
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(get_shape(task_obj)))
        intake = self._make_intake(runner)
        intake.run("t-1", "prompt", recv_at=1.0, ack_at=2.0)
        self.assertTrue(os.path.exists(self.log_file))
        with open(self.log_file, "r", encoding="utf-8") as fh:
            line = fh.readline().strip()
        rec = json.loads(line)
        self.assertEqual(rec["task_id"], "t-1")
        self.assertEqual(rec["path"], "native")
        self.assertIsNotNone(rec["a2a_publish"])
        self.assertIsNotNone(rec["reply_complete"])

    def test_fetch_reply_parse_failure_unknown(self):
        def runner(cmd, **kwargs):
            return FakeProc(0, "not json at all")
        intake = self._make_intake(runner)
        state, reply = intake.fetch_reply("t-1")
        self.assertEqual(state, "unknown")
        self.assertIsNone(reply)

    def test_fetch_reply_tolerates_bare_task(self):
        task_obj = {
            "id": "t-1",
            "status": "completed",
            "history": [{"from": "target-bot", "payload": {"result": "bare"}}],
        }
        def runner(cmd, **kwargs):
            return FakeProc(0, json.dumps(task_obj))
        intake = self._make_intake(runner)
        state, reply = intake.fetch_reply("t-1")
        self.assertEqual(state, "completed")
        self.assertEqual(reply, "bare")

    def test_native_disabled_no_publish(self):
        cfg = NativeConfig(native_intake=False, target_bot="b")
        intake = NativeIntake(cfg)
        result = intake.run("t-1", "prompt")
        self.assertEqual(result["path"], "fallback")
        self.assertEqual(result["reason"], "native-disabled")

    def test_stage_timings_and_poll_stats(self):
        now = [1000.0]
        def clock():
            now[0] += 1.0
            return now[0]
        calls = {"get": 0}
        def runner(cmd, **kwargs):
            if "send" in cmd:
                return FakeProc(0, json.dumps(send_shape()))
            calls["get"] += 1
            if calls["get"] == 1:
                task = {"id": "t-1", "status": "working", "history": [
                    {"from": "target-bot", "state": "working", "ts": 1005.0,
                     "payload": {}}]}
            else:
                task = {"id": "t-1", "status": "completed", "history": [
                    {"from": "target-bot", "state": "working", "ts": 1005.0,
                     "payload": {}},
                    {"from": "target-bot", "ts": 1010.0,
                     "payload": {"result": "reply text"}}]}
            return FakeProc(0, json.dumps(get_shape(task)))
        self.cfg.inprocess_get = False
        intake = self._make_intake(runner, clock=clock)
        result = intake.run("t-1", "hi", recv_at=999.0, ack_at=999.5)
        self.assertEqual(result["path"], "native")
        t = result["timings"]
        self.assertIsNotNone(t["publish_start"])
        self.assertGreaterEqual(t["publish_done"], t["publish_start"])
        self.assertIsNotNone(t["first_working_at"])
        self.assertEqual(t["claim_at"], 1005.0)
        self.assertEqual(t["turn_start_at"], 1005.0)
        self.assertEqual(t["reply_at"], 1010.0)
        self.assertEqual(t["polls"], 2)
        self.assertEqual(t["subprocess_polls"], 2)
        self.assertEqual(t["inprocess_polls"], 0)

    def test_inprocess_get_avoids_subprocess_poll(self):
        client = os.path.join(self.tmpdir, "fake_client.py")
        with open(client, "w") as fh:
            fh.write(
                "def rpc(url, method, params, key=None, rpc_id=1, insecure=False):\n"
                "    assert method == 'tasks/get'\n"
                "    return {'result': {'task': {'id': params['id'],"
                " 'status': 'completed', 'history': ["
                "{'from': 'target-bot', 'payload': {'result': 'inproc'}}]}}}\n")
        key = os.path.join(self.tmpdir, "key")
        with open(key, "w") as fh:
            fh.write("bearer-test\n")
        self.cfg.a2a_client = client
        self.cfg.key_file = key
        self.cfg.inprocess_get = True
        def runner(cmd, **kwargs):
            if "send" in cmd:
                return FakeProc(0, json.dumps(send_shape()))
            raise AssertionError("subprocess get must not run")
        intake = self._make_intake(runner)
        result = intake.run("t-1", "hi")
        self.assertEqual(result["reply"], "inproc")
        self.assertEqual(result["timings"]["inprocess_polls"], 1)
        self.assertEqual(result["timings"]["subprocess_polls"], 0)

    def test_inprocess_get_failure_falls_back_to_subprocess(self):
        client = os.path.join(self.tmpdir, "broken_client.py")
        with open(client, "w") as fh:
            fh.write("def rpc(*a, **k):\n    raise RuntimeError('down')\n")
        self.cfg.a2a_client = client
        self.cfg.key_file = ""
        self.cfg.inprocess_get = True
        def runner(cmd, **kwargs):
            if "send" in cmd:
                return FakeProc(0, json.dumps(send_shape()))
            return FakeProc(0, json.dumps(get_shape()))
        intake = self._make_intake(runner)
        result = intake.run("t-1", "hi")
        self.assertEqual(result["path"], "native")
        self.assertEqual(result["timings"]["subprocess_polls"], 1)


if __name__ == "__main__":
    unittest.main()


class TestHonestTyping(unittest.TestCase):
    def test_queued_unclaimed_turn_never_types(self):
        tmpdir = tempfile.mkdtemp()
        cfg = NativeConfig(
            native_intake=True, target_bot="target-bot", timeout_s=2,
            poll_s=0.5, a2a_client="/bin/true", a2a_url="https://x",
            key_file="/tmp/k", secret_file="/tmp/s",
            state_file=os.path.join(tmpdir, "state.json"),
            log_file=os.path.join(tmpdir, "log.jsonl"),
            inprocess_get=False)
        now = [1000.0]
        def runner(cmd, **kwargs):
            task = {"id": "t-1", "status": "submitted", "history": []}
            return FakeProc(0, json.dumps(get_shape(task)))
        intake = NativeIntake(cfg, runner=runner,
                              clock=lambda: now[0],
                              sleep=lambda x: now.__setitem__(0, now[0] + x))
        typing_calls = []
        intake.run("t-1", "prompt",
                   typing_cb=lambda: typing_calls.append(True))
        self.assertEqual(typing_calls, [])
