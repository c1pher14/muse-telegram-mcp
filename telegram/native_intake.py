"""Native-intake pilot for Telegram daemon.

Publishes signed A2A tasks via a CLI client subprocess and waits for the
bot's native agent turn to close them. Falls back to browser intake on
stall or failure. First reply wins; never duplicate, never lose.
"""

from __future__ import annotations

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
        raw = self._run_get(task_id)
        if raw is None:
            return "unknown", None
        task_obj = self._unwrap_task(raw)
        if task_obj is None:
            return "unknown", None
        status = self._extract_status(task_obj)
        reply = self._extract_reply(task_obj, self.cfg.target_bot)
        return status, reply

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
        try:
            published = self.publish(task_id, prompt)
        except Exception:
            published = False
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

        # Fire typing immediately at start, then every ~4s.
        last_typing = publish_at - 4.0
        if typing_cb is not None:
            try:
                typing_cb()
            except Exception:
                pass
            last_typing = self._clock()

        while True:
            now = self._clock()
            if now - last_typing >= 4.0:
                try:
                    if typing_cb is not None:
                        typing_cb()
                except Exception:
                    pass
                last_typing = now

            state, reply = self.fetch_reply(task_id)
            if state in {"completed", "failed", "canceled"}:
                break
            if now >= deadline:
                break
            self._sleep(poll_s)

        # Final check on timeout.
        if state == "working" or self._clock() >= deadline:
            state, reply = self.fetch_reply(task_id)

        complete_at = self._clock()
        record["reply_complete"] = complete_at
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
