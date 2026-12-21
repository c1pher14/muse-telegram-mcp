"""Native-intake pilot for Telegram daemon.

Publishes signed A2A tasks via a CLI client subprocess and waits for the
bot's native agent turn to close them. Falls back to browser intake on
stall or failure. First reply wins; never duplicate, never lose.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

_SEVEN_DAYS_S = 7 * 24 * 60 * 60
_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_.-]")


def task_id_for(bot: str, chat_id: int | str, first_update_id: int | str) -> str:
    """Build a deterministic task id.

    chat_id may be negative; it is kept as-is. Other components are
    sanitized so only safe filename characters remain.
    """
    safe_bot = _SANITIZE_RE.sub("-", str(bot))
    safe_update = _SANITIZE_RE.sub("-", str(first_update_id))
    return f"tg-{safe_bot}-{chat_id}-{safe_update}"


@dataclass
class NativeConfig:
    native_intake: bool = False
    target_bot: str = ""
    timeout_s: int = 30
    poll_s: float = 0.5
    a2a_client: str = ""
    a2a_url: str = ""
    key_file: str = ""
    secret_file: str = ""
    trust_key_file: str = ""
    frm: str = "native-intake"
    state_file: str = ""
    log_file: str = ""
    inprocess_get: bool = True

    @classmethod
    def from_env(cls) -> "NativeConfig":
        def flag(name: str, default: str = "0") -> bool:
            return os.environ.get(name, default).strip() in {"1", "true", "TRUE", "yes", "on"}

        def num(name: str, default: int) -> int:
            try:
                return int(os.environ.get(name, default).strip())
            except (TypeError, ValueError):
                return default

        def fnum(name: str, default: float) -> float:
            try:
                return float(os.environ.get(name, default).strip())
            except (TypeError, ValueError):
                return default

        return cls(
            native_intake=flag("NATIVE_INTAKE", "0"),
            target_bot=os.environ.get("NATIVE_TARGET_BOT", ""),
            timeout_s=num("NATIVE_TIMEOUT_S", 30),
            poll_s=fnum("NATIVE_POLL_S", 0.5),
            a2a_client=os.environ.get("NATIVE_A2A_CLIENT", ""),
            a2a_url=os.environ.get("NATIVE_A2A_URL", ""),
            key_file=os.environ.get("NATIVE_A2A_KEY_FILE", ""),
            secret_file=os.environ.get("NATIVE_A2A_SECRET_FILE", ""),
            trust_key_file=os.environ.get("NATIVE_A2A_TRUST_KEY_FILE", ""),
            frm=os.environ.get("NATIVE_A2A_FROM", "native-intake"),
            state_file=os.environ.get("NATIVE_STATE_FILE", ""),
            log_file=os.environ.get("NATIVE_LOG_FILE", ""),
            inprocess_get=flag("NATIVE_INPROCESS_GET", "1"),
        )


class NativeIntake:
    """Publish A2A tasks and wait for native bot replies."""

    def __init__(
        self,
        cfg: NativeConfig,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._runner = runner
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}
        self._state_loaded = False
        self._client_mod: Any = None
        self._client_mod_tried = False
        self._bearer_key: Optional[str] = None
        self.poll_stats = {"polls": 0, "subprocess_polls": 0,
                           "inprocess_polls": 0, "poll_ms_total": 0.0}

    # ------------------------------------------------------------------ #
    # State helpers
    # ------------------------------------------------------------------ #
    def _load_state_locked(self) -> None:
        if self._state_loaded:
            return
        self._state_loaded = True
        path = self.cfg.state_file
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self._state = {str(k): v for k, v in data.items()}
        except (OSError, json.JSONDecodeError):
            self._state = {}

    def _prune_locked(self, now: Optional[float] = None) -> None:
        if now is None:
            now = self._clock()
        cutoff = now - _SEVEN_DAYS_S
        keep: dict[str, dict[str, Any]] = {}
        for tid, entry in self._state.items():
            try:
                delivered_at = float(entry.get("delivered_at", 0))
            except (TypeError, ValueError):
                delivered_at = 0.0
            if delivered_at >= cutoff:
                keep[tid] = entry
        self._state = keep

    def _write_state_locked(self) -> None:
        path = self.cfg.state_file
        if not path:
            return
        self._prune_locked()
        tmp = f"{path}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._state, fh)
            os.replace(tmp, path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def was_delivered(self, task_id: str) -> bool:
        with self._lock:
            self._load_state_locked()
            return task_id in self._state

    def mark_delivered(self, task_id: str, path: str = "native") -> None:
        with self._lock:
            self._load_state_locked()
            self._state[task_id] = {
                "delivered_at": self._clock(),
                "path": path,
            }
            self._write_state_locked()

    # ------------------------------------------------------------------ #
    # Instrumentation
    # ------------------------------------------------------------------ #
    def _log(self, record: dict[str, Any]) -> None:
        path = self.cfg.log_file
        if not path:
            return
        try:
            line = json.dumps(record, separators=(",", ":"))
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # A2A client wrappers
    # ------------------------------------------------------------------ #
    def _run_send(self, task_id: str, prompt: str) -> tuple[bool, Optional[dict[str, Any]]]:
        cfg = self.cfg
        payload = json.dumps({"message": prompt, "originator": "telegram-native-intake"})
        cmd = [
            sys.executable,
            cfg.a2a_client,
            "--url", cfg.a2a_url,
            "--key-file", cfg.key_file,
            "send",
            "--from", cfg.frm,
            "--to", cfg.target_bot,
            "--type", "request",
            "--task", task_id,
            "--secret-file", cfg.secret_file,
            "--ed25519-key-file", cfg.trust_key_file,
            "--payload", payload,
        ]
        try:
            proc = self._runner(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return False, None
        if proc.returncode != 0:
            return False, None
        result = self._first_json_object(proc.stdout)
        if not isinstance(result, dict):
            return False, None
        if result.get("error") is not None:
            return False, result
        if not result.get("result"):
            return False, result
        # Real send shape: result.task.history[].signed / trust_verified / trust_chain_ok
        task_obj = result.get("result", {}).get("task") if isinstance(result.get("result"), dict) else None
        history = task_obj.get("history") if isinstance(task_obj, dict) else None
        if isinstance(history, list) and history:
            last = history[-1]
            if isinstance(last, dict):
                for key in ("signed", "trust_verified", "trust_chain_ok"):
                    if key in last and last[key] is False:
                        return False, result
        return True, result

    def _run_get(self, task_id: str) -> Optional[dict[str, Any]]:
        cfg = self.cfg
        cmd = [
            sys.executable,
            cfg.a2a_client,
            "--url", cfg.a2a_url,
            "--key-file", cfg.key_file,
            "get",
            "--task", task_id,
        ]
        try:
            proc = self._runner(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return self._first_json_object(proc.stdout)

    def _load_client_module(self) -> Any:
        """Import the A2A client once for in-process tasks/get polls.

        The send path stays a subprocess (signing counters are safer in
        the client's own process/flock). Polling via subprocess cost a
        Python interpreter spawn every poll_s; the client exposes
        rpc(url, method, params, key) so a get is one HTTP call.
        Returns None (subprocess fallback) on any failure.
        """
        if self._client_mod_tried:
            return self._client_mod
        self._client_mod_tried = True
        if not self.cfg.inprocess_get or not self.cfg.a2a_client:
            return None
        try:
            spec = importlib.util.spec_from_file_location(
                "native_a2a_client", self.cfg.a2a_client)
            if spec is None or spec.loader is None:
                return None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if not callable(getattr(mod, "rpc", None)):
                return None
            if self.cfg.key_file:
                with open(self.cfg.key_file, "r", encoding="utf-8") as fh:
                    self._bearer_key = fh.read().strip() or None
            self._client_mod = mod
        except Exception:
            self._client_mod = None
            self._bearer_key = None
        return self._client_mod

    def _get_task_raw(self, task_id: str) -> Optional[dict[str, Any]]:
        """One tasks/get, in-process when possible. Updates poll_stats."""
        started = time.monotonic()
        self.poll_stats["polls"] += 1
        mod = self._load_client_module()
        raw = None
        if mod is not None:
            try:
                raw = mod.rpc(self.cfg.a2a_url, "tasks/get",
                              {"id": task_id}, key=self._bearer_key)
                if isinstance(raw, dict) and "error" not in raw:
                    self.poll_stats["inprocess_polls"] += 1
                else:
                    raw = None
            except Exception:
                raw = None
        if raw is None:
            self.poll_stats["subprocess_polls"] += 1
            raw = self._run_get(task_id)
        self.poll_stats["poll_ms_total"] += (time.monotonic() - started) * 1000.0
        return raw

    @staticmethod
    def _extract_stage_times(task_obj: Any, target_bot: str) -> dict[str, Any]:
        """Claim/turn timestamps from task history when the server stamps
        them (ts/timestamp/created_at, epoch or ISO). Unknown stays None;
        never invent a stage time."""
        out: dict[str, Any] = {"claim_at": None, "turn_start_at": None,
                               "reply_at": None}
        if not isinstance(task_obj, dict):
            return out
        history = task_obj.get("history")
        if not isinstance(history, list):
            return out
        for msg in history:
            if not isinstance(msg, dict):
                continue
            ts = None
            for key in ("ts", "timestamp", "created_at", "at"):
                value = msg.get(key)
                if isinstance(value, (int, float)) and value > 0:
                    ts = float(value)
                    break
            if ts is None:
                continue
            payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
            state = str(msg.get("state") or payload.get("state") or "")
            if msg.get("from") == target_bot:
                if out["claim_at"] is None:
                    out["claim_at"] = ts
                if state in ("working", "in_progress", "started") and out["turn_start_at"] is None:
                    out["turn_start_at"] = ts
                if isinstance(payload.get("result"), str) and payload["result"]:
                    out["reply_at"] = ts
        return out

    @staticmethod
    def _first_json_object(text: str) -> Any:
        decoder = json.JSONDecoder()
        idx = 0
        n = len(text)
        while idx < n:
            # skip whitespace
            while idx < n and text[idx].isspace():
                idx += 1
            if idx >= n:
                break
            try:
                obj, end = decoder.raw_decode(text, idx)
                return obj
            except json.JSONDecodeError:
                idx += 1
        return None

    @staticmethod
    def _unwrap_task(obj: Any) -> Any:
        """Unwrap result.task (real get shape) or tolerate a bare task object."""
        if not isinstance(obj, dict):
            return None
        result = obj.get("result")
        if isinstance(result, dict):
            task = result.get("task")
            if isinstance(task, dict):
                return task
            # tolerate result being the task itself
            if "history" in result or "status" in result:
                return result
        # tolerate bare task at top level
        if "history" in obj or "status" in obj:
            return obj
        return None

    @staticmethod
    def _extract_reply(task_obj: Any, target_bot: str) -> Optional[str]:
        if not isinstance(task_obj, dict):
            return None
        history = task_obj.get("history")
        if not isinstance(history, list):
            return None
        latest: Optional[str] = None
        for msg in history:
            if not isinstance(msg, dict):
                continue
            if msg.get("from") != target_bot:
                continue
            payload = msg.get("payload")
            if isinstance(payload, dict):
                result = payload.get("result")
                if isinstance(result, str) and result:
                    latest = result
        return latest

    @staticmethod
    def _extract_status(task_obj: Any) -> str:
        if not isinstance(task_obj, dict):
            return "unknown"
        status = task_obj.get("status")
        if isinstance(status, str):
            return status
        return "unknown"

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def publish(self, task_id: str, prompt: str) -> bool:
        ok, _ = self._run_send(task_id, prompt)
        return ok

    def fetch_reply(self, task_id: str) -> tuple[str, Optional[str]]:
        status, reply, _stages = self.fetch_reply_staged(task_id)
        return status, reply

    def fetch_reply_staged(self, task_id: str):
        raw = self._get_task_raw(task_id)
        empty = {"claim_at": None, "turn_start_at": None, "reply_at": None}
        if raw is None:
            return "unknown", None, empty
        task_obj = self._unwrap_task(raw)
        if task_obj is None:
            return "unknown", None, empty
        status = self._extract_status(task_obj)
        reply = self._extract_reply(task_obj, self.cfg.target_bot)
        stages = self._extract_stage_times(task_obj, self.cfg.target_bot)
        return status, reply, stages

    def run(
        self,
        task_id: str,
        prompt: str,
        typing_cb: Optional[Callable[[], None]] = None,
        recv_at: Optional[float] = None,
        ack_at: Optional[float] = None,
    ) -> dict[str, Any]:
        start = self._clock()
        record: dict[str, Any] = {
            "task_id": task_id,
            "telegram_recv": recv_at,
            "daemon_ack": ack_at,
            "a2a_publish": None,
            "reply_complete": None,
            "telegram_sent": None,
            "path": "fallback",
            "reason": "",
            "queue_wait_s": None,
            "publish_start": None,
            "publish_done": None,
            "first_working_at": None,
            "claim_at": None,
            "turn_start_at": None,
            "reply_at": None,
            "polls": 0,
            "subprocess_polls": 0,
            "inprocess_polls": 0,
            "poll_ms_total": 0.0,
        }

        # Dedup: already delivered -> no publish.
        with self._lock:
            self._load_state_locked()
            already = task_id in self._state
        if already:
            record["reason"] = "already-delivered"
            record["path"] = "fallback"
            self._log(record)
            return {
                "path": "fallback",
                "reply": None,
                "reason": "already-delivered",
                "timings": {
                    "telegram_recv": recv_at,
                    "daemon_ack": ack_at,
                    "a2a_publish": None,
                    "reply_complete": None,
                    "queue_wait_s": None,
                },
            }

        if not self.cfg.native_intake:
            record["reason"] = "native-disabled"
            self._log(record)
            return {
                "path": "fallback",
                "reply": None,
                "reason": "native-disabled",
                "timings": {
                    "telegram_recv": recv_at,
                    "daemon_ack": ack_at,
                    "a2a_publish": None,
                    "reply_complete": None,
                    "queue_wait_s": None,
                },
            }

        publish_at = self._clock()
        record["a2a_publish"] = publish_at
        record["publish_start"] = publish_at
        polls_before = dict(self.poll_stats)
        try:
            published = self.publish(task_id, prompt)
        except Exception:
            published = False
        record["publish_done"] = self._clock()
        if not published:
            record["reason"] = "publish-failed"
            self._log(record)
            return {
                "path": "fallback",
                "reply": None,
                "reason": "publish-failed",
                "timings": {
                    "telegram_recv": recv_at,
                    "daemon_ack": ack_at,
                    "a2a_publish": publish_at,
                    "reply_complete": None,
                    "queue_wait_s": None,
                },
            }

        timeout_s = self.cfg.timeout_s
        poll_s = max(self.cfg.poll_s, 0.1)
        deadline = publish_at + timeout_s
        reply: Optional[str] = None
        state = "unknown"

        # Honest typing: none while queued/unclaimed. Typing starts
        # only when the bot has actually claimed the task (first
        # working/claim/turn-start evidence) and refreshes ~4s while
        # polls keep proving the turn alive. Wedged/dead polls stop
        # the refresh; terminal state ends it immediately.
        last_typing = None

        while True:
            now = self._clock()

            state, reply, stages = self.fetch_reply_staged(task_id)
            for key in ("claim_at", "turn_start_at", "reply_at"):
                if record[key] is None and stages.get(key) is not None:
                    record[key] = stages[key]
            if state == "working" and record["first_working_at"] is None:
                record["first_working_at"] = self._clock()
            claimed = (
                state == "working"
                or record["first_working_at"] is not None
                or record["claim_at"] is not None
                or record["turn_start_at"] is not None)
            if (claimed and typing_cb is not None
                    and state not in {"completed", "failed", "canceled"}
                    and (last_typing is None or now - last_typing >= 4.0)):
                try:
                    typing_cb()
                except Exception:
                    pass
                last_typing = now
            if state in {"completed", "failed", "canceled"}:
                break
            if now >= deadline:
                break
            self._sleep(poll_s)

        # Final check only when not already terminal (an extra poll
        # after completion is pure added latency).
        if state not in {"completed", "failed", "canceled"} and (
                state == "working" or self._clock() >= deadline):
            state, reply, stages = self.fetch_reply_staged(task_id)
            for key in ("claim_at", "turn_start_at", "reply_at"):
                if record[key] is None and stages.get(key) is not None:
                    record[key] = stages[key]

        complete_at = self._clock()
        record["reply_complete"] = complete_at
        for key in ("polls", "subprocess_polls", "inprocess_polls",
                    "poll_ms_total"):
            record[key] = self.poll_stats[key] - polls_before[key]
        if record["queue_wait_s"] is None and ack_at is not None:
            record["queue_wait_s"] = complete_at - ack_at

        if state == "completed" and reply:
            self.mark_delivered(task_id, "native")
            record["path"] = "native"
            record["reason"] = "native-reply"
            record["telegram_sent"] = complete_at
            self._log(record)
            return {
                "path": "native",
                "reply": reply,
                "reason": "native-reply",
                "timings": {
                    "telegram_recv": recv_at,
                    "daemon_ack": ack_at,
                    "a2a_publish": publish_at,
                    "reply_complete": complete_at,
                    "queue_wait_s": record["queue_wait_s"],
                    "publish_start": record["publish_start"],
                    "publish_done": record["publish_done"],
                    "first_working_at": record["first_working_at"],
                    "claim_at": record["claim_at"],
                    "turn_start_at": record["turn_start_at"],
                    "reply_at": record["reply_at"],
                    "polls": record["polls"],
                    "subprocess_polls": record["subprocess_polls"],
                    "inprocess_polls": record["inprocess_polls"],
                    "poll_ms_total": record["poll_ms_total"],
                },
            }

        if state in {"failed", "canceled"}:
            record["path"] = "fallback"
            record["reason"] = f"native-{state}"
            self._log(record)
            return {
                "path": "fallback",
                "reply": None,
                "reason": f"native-{state}",
                "timings": {
                    "telegram_recv": recv_at,
                    "daemon_ack": ack_at,
                    "a2a_publish": publish_at,
                    "reply_complete": complete_at,
                    "queue_wait_s": record["queue_wait_s"],
                    "publish_start": record["publish_start"],
                    "publish_done": record["publish_done"],
                    "first_working_at": record["first_working_at"],
                    "claim_at": record["claim_at"],
                    "turn_start_at": record["turn_start_at"],
                    "reply_at": record["reply_at"],
                    "polls": record["polls"],
                    "subprocess_polls": record["subprocess_polls"],
                    "inprocess_polls": record["inprocess_polls"],
                    "poll_ms_total": record["poll_ms_total"],
                },
            }

        record["path"] = "fallback"
        record["reason"] = "timeout"
        self._log(record)
        return {
            "path": "fallback",
            "reply": None,
            "reason": "timeout",
            "timings": {
                "telegram_recv": recv_at,
                "daemon_ack": ack_at,
                "a2a_publish": publish_at,
                "reply_complete": complete_at,
                "queue_wait_s": record["queue_wait_s"],
            },
        }

    def check_late(self, task_id: str) -> Optional[str]:
        state, reply = self.fetch_reply(task_id)
        # Only a completed task counts: an interim inform result from a
        # still-working turn must never win over the browser reply.
        return reply if state == "completed" else None

    def forget(self, task_id: str) -> None:
        """Undo mark_delivered (e.g. Telegram send failed after native reply)
        so a redelivered update can retry instead of being dedup-blocked."""
        with self._lock:
            self._load_state_locked()
            if task_id in self._state:
                del self._state[task_id]
                self._write_state_locked()

    # ------------------------------------------------------------------ #
    # Prompt builder
    # ------------------------------------------------------------------ #
    @staticmethod
    def build_prompt(chat_context_header: str, prompt: str) -> str:
        return (
            "This is a live Telegram message. Answer the sender directly. "
            "Close the task with status confirm/completed and set payload.result "
            "to the exact reply text only, with no meta commentary. If you cannot "
            "answer, close failed quickly.\n\n"
            f"{chat_context_header}\n{prompt}"
        )
