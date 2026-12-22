#!/usr/bin/env python3
"""
telegram-daemon.py (generic, one instance per bot)
--------------------------------------------------
Standalone Telegram <-> Muse bridge daemon for a server.

Generalized from telegram-daemon.py v4 (2026-11-16, incl. the
on-demand retry fix, review fixes, and tg_download_file retry). No bot identity is baked
in: every per-bot value comes from the environment (systemd template
units muse-mcp@.service / telegram-daemon@.service + the per-bot env
files under your install dir, e.g. <install-dir>/bots/<name>/).

Replaces the hook-scheduler wake path: polls the Telegram Bot API directly,
sends each message to Muse via that bot's own MUSE_MCP HTTP shim, and
posts Muse's reply back to Telegram.

Runs on a server as a systemd service, independent of the Muse
runtime — so it keeps answering even when the runtime hook scheduler
stalls for hours.

What it handles:
  - Text messages -> Muse via shim -> text reply.
  - Voice notes -> download via getFile -> transcribe with faster-whisper
    (tiny, CPU int8, local) -> transcript to Muse -> text reply.
    (MUSE_MCP has no voice tools, so replies come back as text.)
  - Photos / documents -> download -> attach to the shim call (files=)
    -> Muse -> text reply.
  - Voice replies (OPT-IN only, never the default): when voice is on,
    Muse's text reply is also spoken (Muse's own voice) and sent as a
    Telegram voice message.
      /voice            toggle voice replies on/off for this chat
      /voice <name>     set the voice (e.g. Helio) and turn voice on
      /voice off        turn voice replies off
      "voice <msg>"     one-shot: this reply comes back as voice, once
    Voice generation uses the fork's shim endpoint POST /v1/muse/speech
    (driver generateSpeech, same browser as chat). Falls back to the
    standalone speak.mjs helper if the shim speech call fails. The MP3
    is converted to OGG Opus with ffmpeg for Telegram sendVoice.
  - Images: /image <prompt> asks Muse to generate an image and sends it
    back as a Telegram photo (fork shim POST /v1/muse/image).
  - Voices: /voices [query] searches Muse's 1,202-voice catalog
    (fork shim GET /v1/muse/voices) so you can pick a voice for /voice.
  - Approvals / review: when Muse wants to act on your behalf it shows
    an approval card and waits. The daemon tells you after a reply, and:
      /review         show the pending approval (the review surface)
      /approve        approve it (Muse resumes and replies)
      /always_allow   always allow it (permanent for this approval)
      /deny           deny it
    (fork shim GET /v1/muse/approval + POST /v1/muse/decide.)
  - Commands (owner DM, or group @mention + command):
      /new            next message starts a fresh Muse chat
      /chats          list recent Muse chats
      /open <name>    open a Muse chat by name/index and show recent messages
      /read           show recent messages of the current Muse chat
      /status         Muse connection health (logged in, browser, headless)
      /voice          toggle voice replies on/off (see above)
      /voices         search Muse's voice catalog
      /image <prompt> generate an image with Muse
      /review         show the pending approval (if any)
      /approve        approve the pending Muse approval
      /deny           deny the pending Muse approval
      /help           list these commands

Config (env vars — all per-bot values come from env, no defaults
carry another bot's identity):
  TELEGRAM_BOT_TOKEN  Bot API token for this bot (0600 file or env).
                      Required — refuses to start without it.
  MUSE_SHIM_URL       Base URL of THIS BOT's own MUSE_MCP shim
                      (e.g. http://127.0.0.1:8788/v1). Required —
                      refuses to start without it.
  BOT_USERNAME        Bot username without @ (e.g. ExampleBot).
                      Required — refuses to start without it.
  OWNER_ID            Telegram user id of the owner (required; set
                      OWNER_ID in the environment — no default)
  POLL_TIMEOUT        getUpdates long-poll timeout seconds (default 30)
  STATE_FILE          Where to persist offset + chat state
                      (default ./state.json, relative to the service's
                      WorkingDirectory, i.e. your bot's install dir)
  STATUS_FILE         Where to persist fleet-monitoring status
                      (default ./status.json)
  WHISPER_MODEL       faster-whisper model (default tiny)
  SPEAK_SCRIPT        Fallback speech helper (default ./speak.mjs,
                      alongside this daemon — not per-bot)
  SPEAK_TIMEOUT       Seconds to allow for voice generation (default 240)
  VOICE_MAX_CHARS     Max reply chars to speak (default 1500)
  MUSE_IDLE_TIMEOUT   Seconds of daemon inactivity after which the Muse
                      browser is closed to save RAM (default 600 = 10 min).
                      0 disables idle shutdown. The browser restarts on
                      demand on the next message (cold start ~4-6 s).
                      The daemon keeps running; only the Chrome process
                      stops. state.json records browser_state "up" or
                      "idle-down" so the harness can tell an intentional
                      idle shutdown from a crash or expired session.
  DM_BATCH_MAX        Maximum consecutive text messages combined into one
                      Muse turn (default 8).

Only responds to:
  - DMs from the owner
  - Group messages that @mention the bot (from any group member)

Never responds to:
  - Messages from other bots
  - DMs from anyone other than the owner
  - Group messages that don't mention the bot
"""
import copy
import json
import hashlib
import logging
import os


def _load_dotenv():
    """Load .env (cwd, then repo root) without overwriting real env.

    The README tells strangers to copy .env.example to .env; before
    this, nothing read it and the daemon refused to start with no
    hint why. systemd EnvironmentFile= still wins (already set)."""
    here = os.path.dirname(os.path.abspath(__file__))
    for cand in (os.path.join(os.getcwd(), ".env"),
                 os.path.join(here, "..", ".env")):
        try:
            with open(cand) as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    key, _, value = line.partition("=")
                    key, value = key.strip(), value.strip().strip('"').strip("'")
                    if key and key not in os.environ:
                        os.environ[key] = value
            return
        except OSError:
            continue


_load_dotenv()
import re
import shutil
import socket
import ssl
import http.client
import threading
from concurrent.futures import ThreadPoolExecutor
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import urllib.error
import uuid

# Shared decide classification + wording (ONE approval process for the
# daemon command, the Web App form, and the control panel). The canonical
# copy lives in the MCP dir, next to the form and panel that also use it;
# the daemon imports it from there. Verified to import from the daemon
# process (2026-11-24).
# Directory holding shim_decide.py: MCP_DIR env var, else the mcp/
# directory next to this file's parent directory in the repo checkout.
_MCP_DIR = os.environ.get(
    "MCP_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp"),
)
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)
try:
    import shim_decide
except Exception as _imp_err:
    import logging as _logging
    _logging.critical("FATAL: cannot import shim_decide from %s: %s", _MCP_DIR, _imp_err)
    raise SystemExit(1)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("telegram-daemon")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
MUSE_SHIM_URL = os.environ.get("MUSE_SHIM_URL", "")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "")

# Short aliases the crew actually types in the group: comma-separated, no "@",
# case-insensitive. Unset/empty means only the full username counts.
BOT_ALIASES = [
    a.strip().lstrip("@")
    for a in (os.environ.get("BOT_ALIASES") or "").split(",")
    if a.strip().lstrip("@")
]

# Longest first, so "@ExampleBot" wins over a shorter alias prefix.
_MENTION_NAMES = sorted(
    {n for n in [BOT_USERNAME, *BOT_ALIASES] if n}, key=len, reverse=True
)
_MENTION_NAMES_LOWER = {n.lower() for n in _MENTION_NAMES}

# Matches @username or @alias as a standalone token IN THE TEXT, so a typed
# "@Example" (no autocomplete, no mention entity) still wakes the bot.
# Lookarounds: (?<![A-Za-z0-9_/.]) stops emails/URLs matching;
#              (?![A-Za-z0-9_]) stops "@ExampleBot2" matching "@ExampleBot".
# @everyone/@all wake every bot in the group, exactly like an individual
# @mention, and are stripped from the text by the same sub() path.
_MENTION_ALTS = ["everyone", "all"] + [re.escape(n) for n in _MENTION_NAMES]
MENTION_ME_RE = re.compile(
    r"(?<![A-Za-z0-9_/.])@(?:" + "|".join(_MENTION_ALTS) + r")(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def mentions_me(text):
    """True when the text @mentions this bot by full username or short alias."""
    return MENTION_ME_RE.search(text or "") is not None
if "OWNER_ID" not in os.environ or not os.environ["OWNER_ID"].strip():
    raise SystemExit(
        "FATAL: OWNER_ID env var is required (Telegram user id of the owner)"
    )
OWNER_ID = int(os.environ["OWNER_ID"])
POLL_TIMEOUT = int(os.environ.get("POLL_TIMEOUT", "30"))
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
STATUS_FILE = os.environ.get("STATUS_FILE", "status.json")
TIMING_FILE = os.environ.get(
    "TIMING_FILE",
    os.path.join(os.path.dirname(os.path.abspath(STATUS_FILE)),
                 "timings.jsonl"))


_TIMING_LOCK = threading.Lock()


def _timing(stage, message_id=None, at=None, **kw):
    """Append one per-message stage timestamp as JSONL (fix 5).

    Stages: telegram_recv, ack_sent, ack_failed, daemon_ack (alias of
    ack_sent), reply_sent, reply_failed, telegram_sent (alias of
    reply_sent), native_stages, race_result, shim_start,
    composer_ready, prompt_sent, first_delta, reply_complete, restart,
    watchdog. Never raises; no message text is recorded.

    ts/at are the EVENT time (when the stage actually happened, e.g.
    ack message accepted by Telegram), not the write time: pass at=
    when the event predates this call. wts is the write time. Legacy
    rows (pre-round-6) have ts=write time and at=event time, and their
    daemon_ack was emitted without verifying the ack send succeeded,
    so legacy recv->ack samples are invalid for latency gates; only
    ack_sent/reply_sent rows are verified user-visible stages."""
    try:
        now = time.time()
        event = at if isinstance(at, (int, float)) and at > 0 else now
        rec = {"ts": event, "at": event, "wts": now, "stage": stage,
               "message_id": message_id}
        rec.update(kw)
        line = json.dumps(rec) + "\n"
        with _TIMING_LOCK:
            with open(TIMING_FILE, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


def _send_ack(chat_id, message_id, prompts_count, received_at,
              msg_date=None):
    """Send the receipt ack and record verified ack timing stages.

    Emits telegram_recv (event time = batch arrival) before the send
    attempt, then ack_sent + daemon_ack alias ONLY if Telegram
    accepted the ack message; ack_failed otherwise. Returns the
    ack-sent epoch, or 0.0 when the ack did not go out. Receipt ack
    only, no typing: the turn may still be queued behind another
    turn, and typing must mean the bot is actually working."""
    extra = {}
    if isinstance(msg_date, (int, float)) and msg_date > 0:
        # Telegram server receipt time (1s resolution); informational,
        # received_at stays the gate start (batch arrival at daemon).
        extra["msg_date"] = msg_date
    _timing("telegram_recv", message_id, at=received_at,
            chat_id=chat_id, **extra)
    ack = ("Got it." if prompts_count == 1 else
           f"Got it. Bundling {prompts_count} queued messages into one turn.")
    try:
        sent = send_reply(chat_id, ack, notify=False)
    except Exception as e:
        log.warning("prompt acknowledgement failed: %s", e)
        _timing("ack_failed", message_id, chat_id=chat_id,
                batched=prompts_count, reason="exception")
        return 0.0
    if not sent:
        log.warning("prompt acknowledgement send failed in chat %s", chat_id)
        _timing("ack_failed", message_id, chat_id=chat_id,
                batched=prompts_count, reason="send_failed")
        return 0.0
    ack_at = time.time()
    _timing("ack_sent", message_id, at=ack_at, chat_id=chat_id,
            batched=prompts_count)
    # Alias for watchdog/duplicate-check consumers keyed on daemon_ack.
    _timing("daemon_ack", message_id, at=ack_at, chat_id=chat_id,
            batched=prompts_count, sent=True)
    return ack_at
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "tiny")
SPEAK_SCRIPT = os.environ.get(
    "SPEAK_SCRIPT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "speak.mjs"),
)
SPEAK_TIMEOUT = int(os.environ.get("SPEAK_TIMEOUT", "240"))
VOICE_MAX_CHARS = int(os.environ.get("VOICE_MAX_CHARS", "1500"))
MUSE_IDLE_TIMEOUT = int(os.environ.get("MUSE_IDLE_TIMEOUT", "600"))
DM_BATCH_MAX = max(1, int(os.environ.get("DM_BATCH_MAX", "8")))
# --- Native-intake pilot (env-gated, default off) -------------------------
# This daemon file is shared by several bots; only a bot whose env sets
# NATIVE_INTAKE=1 (plus NATIVE_TARGET_BOT and the NATIVE_A2A_* settings
# read by native_intake.NativeConfig.from_env) ever loads the sibling
# native_intake module. Any failure here leaves the browser path exactly
# as before; rollback is NATIVE_INTAKE=0 plus a daemon restart.
_NATIVE_LOCK = threading.Lock()
_NATIVE_STATE = {"tried": False, "intake": None, "mod": None, "target": ""}


def _native_intake():
    """Return (intake, module, target_bot) or (None, None, "") if off/unusable."""
    with _NATIVE_LOCK:
        if _NATIVE_STATE["tried"]:
            return (_NATIVE_STATE["intake"], _NATIVE_STATE["mod"],
                    _NATIVE_STATE["target"])
        _NATIVE_STATE["tried"] = True
        try:
            if os.environ.get("NATIVE_INTAKE", "").strip().lower() not in (
                    "1", "true", "yes", "on"):
                return None, None, ""
            target = os.environ.get("NATIVE_TARGET_BOT", "").strip()
            if not target:
                log.warning("native intake on but NATIVE_TARGET_BOT empty; browser path")
                return None, None, ""
            import native_intake as _ni
            cfg = _ni.NativeConfig.from_env()
            if not cfg.native_intake:
                return None, None, ""
            _NATIVE_STATE.update(intake=_ni.NativeIntake(cfg), mod=_ni,
                                 target=target)
            log.info("native intake enabled (target=%s timeout=%ss)",
                     target, cfg.timeout_s)
        except Exception:
            log.exception("native intake init failed; browser path")
            _NATIVE_STATE.update(intake=None, mod=None, target="")
        return (_NATIVE_STATE["intake"], _NATIVE_STATE["mod"],
                _NATIVE_STATE["target"])


def _native_attempt(chat_id, prompt, voice_once, new_thread, chat,
                    batch_offset, prompts, received_at, ack_at,
                    first_update_id):
    """Try the native path for one text turn.

    Returns dict: action "native" (bubbles ready), "already" (delivered
    earlier; caller advances offsets, sends nothing), or "browser"
    (caller runs the existing browser turn; published=True means a
    native task may still land late, so check_late before sending).
    Never raises.
    """
    out = {"action": "browser", "bubbles": None, "task_id": None,
           "intake": None, "published": False, "timings": None}
    if voice_once or new_thread or chat is not None:
        return out
    # Chat isolation (2026-12-21): the native A2A path runs in the bot's
    # main session — there is no per-Telegram-chat thread on that path
    # today, so a native turn would land in main chat mixed with
    # everything else. Isolation is the default; native only runs when
    # an operator explicitly asserts a proven isolated native route.
    if os.environ.get("NATIVE_ISOLATED", "").strip().lower() not in ("1", "true", "yes", "on"):
        return out
    intake, mod, target = _native_intake()
    if intake is None:
        return out
    out["intake"] = intake
    if first_update_id is None:
        first_update_id = batch_offset - len(prompts)
    try:
        task_id = mod.task_id_for(target, chat_id, first_update_id)
    except Exception:
        log.exception("native intake: task_id_for failed; browser path")
        return out
    out["task_id"] = task_id
    try:
        if intake.was_delivered(task_id):
            out["action"] = "already"
            return out
    except Exception:
        log.exception("native intake: was_delivered failed; browser path")
        return out

    def _typing():
        try:
            tg_call("sendChatAction",
                    {"chat_id": chat_id, "action": "typing"}, timeout=15)
        except Exception:
            pass

    try:
        result = intake.run(task_id, mod.NativeIntake.build_prompt("", prompt),
                            typing_cb=_typing,
                            recv_at=received_at or None,
                            ack_at=ack_at or None) or {}
    except Exception:
        # run() may have published before raising; a late check is a
        # harmless read, so treat the task as published.
        log.exception("native intake: run raised for %s; browser path", task_id)
        out["published"] = True
        return out
    out["timings"] = result.get("timings")
    reason = result.get("reason") or ""
    if result.get("path") == "native" and result.get("reply"):
        out.update(action="native", bubbles=[result["reply"]], published=True)
        log.info("native intake: reply via native path (%s)", task_id)
    elif reason == "already-delivered":
        out["action"] = "already"
    else:
        out["published"] = reason not in (
            "native-disabled", "publish-failed", "already-delivered")
        log.info("native intake: fallback to browser (%s, %s)", task_id, reason)
    return out


def _native_race_enabled():
    # Racing dedups the visible reply, NOT execution: both turns run
    # with the same tools and can both act (send/order/message). It is
    # therefore gated on an explicit duplicate-execution acknowledgement
    # in addition to NATIVE_RACE, for canary/sandbox use only until the
    # A2A server offers atomic cancel-before-claim.
    race = os.environ.get("NATIVE_RACE", "").strip().lower() in (
        "1", "true", "yes", "on")
    ack = os.environ.get(
        "NATIVE_RACE_ALLOW_DUPLICATE_EXECUTION", "").strip().lower() in (
        "1", "true", "yes", "on")
    return race and ack


def _first_reply_wins(native_fn, browser_fn, timeout_s=180.0):
    """Race native vs browser turns; first successful reply wins.

    Exactly-once: a claim lock ensures only one winner is ever
    returned for delivery, even if both finish in the same instant.
    A failure from one path does not end the race while the other is
    still running. Loser results are returned in "loser" for dedup
    bookkeeping (mark native delivered / suppress relay) but must
    never be sent. Known side effect: the browser prompt may already
    be in the Muse thread when native wins; its reply is discarded
    and relay-suppressed by the caller.
    Returns {winner, bubbles, muse_ok, native, loser, error}.
    """
    import queue as _queue
    results = _queue.Queue()
    claim = threading.Lock()
    claimed = {"winner": None}

    def run(name, fn):
        try:
            outcome = fn()
        except Exception as exc:  # never let a racer kill the turn
            outcome = {"ok": False, "bubbles": None, "error": str(exc)}
        results.put((name, outcome))

    threads = [threading.Thread(target=run, args=("native", native_fn),
                                 daemon=True),
               threading.Thread(target=run, args=("browser", browser_fn),
                                 daemon=True)]
    for t in threads:
        t.start()
    deadline = time.time() + timeout_s
    seen = {}
    while len(seen) < 2:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        try:
            name, outcome = results.get(timeout=remaining)
        except Exception:
            break
        seen[name] = outcome
        if outcome.get("ok") and outcome.get("bubbles"):
            with claim:
                if claimed["winner"] is None:
                    claimed["winner"] = name
            if claimed["winner"] == name:
                # Drain the loser briefly for dedup bookkeeping only
                # if it is already done; never wait on it.
                loser_name = "browser" if name == "native" else "native"
                loser = seen.get(loser_name)
                return {"winner": name,
                        "bubbles": outcome["bubbles"],
                        "muse_ok": True,
                        "native": seen.get("native"),
                        "loser": loser,
                        "error": None}
    # No winner: surface whichever outcome exists (browser sorry
    # bubble / relay-pending empty bubbles are handled by caller).
    browser = seen.get("browser") or {}
    return {"winner": None,
            "bubbles": browser.get("bubbles"),
            "muse_ok": bool(browser.get("muse_ok")),
            "native": seen.get("native"),
            "loser": None,
            "error": browser.get("error")}



INBOUND_REACTION = "👀"
_MUSE_STATUS = {"ok": True, "error": None, "error_at": 0, "success_at": 0}
_POLL_STATUS = {"ok": True, "at": 0, "pending": 0}
_TURN_STATUS = {"in_turn": False, "started_at": 0}
_MUSE_TURN_LOCK = threading.Lock()
_STATE_LOCK = threading.RLock()
_MEDIA_LOCK = threading.Lock()
# Keyed shard executors (round 7): text/voice/media turns for one
# route_key (chat[:topic], the isolation-thread granularity) run FIFO on
# one single-thread shard, so per-chat order holds across kinds while
# different chats run in parallel. Voice/media used to run synchronously
# in the poll loop (transcribe + 300s turn + TTS), stalling acks/polling
# for every other chat. crc32 (not hash()) keeps shard choice stable.
# Global _MUSE_TURN_LOCK still serializes browser turns; shards overlap
# transcribe/TTS/send work. Queued turn = no typing (typing starts in
# the worker when the turn actually starts).
import zlib as _zlib


class _ShardExecutor:
    def __init__(self, shards=4):
        self._shards = [ThreadPoolExecutor(max_workers=1,
                                           thread_name_prefix=f"muse-turn-{i}")
                        for i in range(shards)]

    # shard_key/fn are positional-only: worker kwargs (e.g.
    # process_text_turn's route_key=) must pass through untouched.
    # Naming the first param route_key crashed every text turn with
    # "got multiple values for argument 'route_key'" (2026-12-21).
    def submit(self, shard_key, fn, /, *args, **kwargs):
        idx = _zlib.crc32(str(shard_key).encode()) % len(self._shards)
        return self._shards[idx].submit(fn, *args, **kwargs)


_TURN_EXECUTOR = _ShardExecutor(shards=4)

TG_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}"

HELP_TEXT = (
    "Commands:\n"
    "/new - start a fresh Muse chat (next message goes to a new thread)\n"
    "/chats [page] - list your recent Muse chats, 10 per page\n"
    "/open <name> [page] - open a Muse chat by name and show recent messages, 8 per page\n"
    "/read [page] - show the current Muse chat, 8 per page\n"
    "/status - check the Muse connection\n"
    "/stop - stop the running turn\n"
    "/voice - toggle voice replies on/off (voice comes back as a voice message)\n"
    "/voice <name> - use a different voice and turn voice on\n"
    "/voice off - turn voice replies off\n"
    "/voices [query] - search Muse's voice catalog (e.g. /voices british female)\n"
    "/image <prompt> - generate an image with Muse\n"
    "/review - show the pending Muse approval, if any\n"
    "/approve - approve the pending Muse approval once\n"
    "/allow - same as /approve\n"
    "/always_allow - always allow the pending Muse approval\n"
    "/always - same as /always_allow\n"
    "/deny - deny the pending Muse approval\n"
    "/app - open the Mini App chat\n"
    "/help - show this list\n\n"
    "You can also send voice notes (I'll transcribe them) and photos.\n"
    "Prefix a message with 'voice ' and that reply comes back as voice, once."
)

_whisper_model = None


def get_whisper_model():
    """Load faster-whisper lazily, only when a voice note arrives."""
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel

        log.info("Loading Whisper model %s ...", WHISPER_MODEL)
        _whisper_model = WhisperModel(
            WHISPER_MODEL, device="cpu", compute_type="int8"
        )
        log.info("Whisper model %s loaded", WHISPER_MODEL)
    return _whisper_model


def tg_call(method, payload=None, timeout=60):
    url = f"{TG_API}/{method}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        d = json.load(resp)
    # Telegram always answers with an {"ok": bool, ...} envelope, even
    # on HTTP 200. An ok:false reply used to be returned raw, so a
    # refused send looked like success (send_reply returned True and
    # the offset gate advanced). Raise so every caller sees it as the
    # failure it is; all callers already catch exceptions. A missing
    # "ok" key is tolerated (non-envelope response). This also guards
    # the getUpdates poll site, which goes through tg_call and whose
    # except path already marks _POLL_STATUS failed.
    if isinstance(d, dict) and d.get("ok") is False:
        raise RuntimeError(
            "Telegram API %s failed: %s" % (method, d.get("description") or d)
        )
    return d


# Telegram command names may only contain lowercase a-z, 0-9 and
# underscore (no hyphens): a hyphenated name makes setMyCommands
# return 400 on EVERY scope and the menu never sets (Issue 12,
# Dec 1 2026: 'always-allow' broke all 4 scopes on every start).
BOT_COMMANDS = [
    {"command": "new", "description": "Start a fresh Muse chat"},
    {"command": "chats", "description": "List your recent Muse chats"},
    {"command": "open", "description": "Open a Muse chat by name"},
    {"command": "read", "description": "Show recent messages of the current chat"},
    {"command": "status", "description": "Check the Muse connection"},
    {"command": "stop", "description": "Stop the running turn"},
    {"command": "voice", "description": "Toggle voice replies on/off"},
    {"command": "voices", "description": "Search Muse's voice catalog"},
    {"command": "image", "description": "Generate an image with Muse"},
    {"command": "review", "description": "Show the pending Muse approval"},
    {"command": "approve", "description": "Approve the pending Muse approval once"},
    {"command": "allow", "description": "Same as /approve"},
    {"command": "always_allow", "description": "Always allow the pending Muse approval"},
    {"command": "always", "description": "Same as /always_allow"},
    {"command": "deny", "description": "Deny the pending Muse approval"},
    {"command": "app", "description": "Open the Mini App chat"},
    {"command": "help", "description": "Show all commands"},
]


def set_bot_commands():
    """Set the Telegram menu on every scope, best-effort.

    2026-11-16: the default scope had the new menu but the owner's DM still
    showed the old /pause /resume /who /active menu — the old list had
    been set on the chat-specific scope for his DM, which overrides the
    default. Setting every scope (default, all_private_chats,
    all_group_chats, and the owner DM) prevents a stale scope from
    shadowing the new menu again.
    """
    scopes = [
        None,
        {"type": "all_private_chats"},
        {"type": "all_group_chats"},
        {"type": "chat", "chat_id": OWNER_ID},
    ]
    done = 0
    for scope in scopes:
        payload = {"commands": BOT_COMMANDS}
        if scope is not None:
            payload["scope"] = scope
        try:
            tg_call("setMyCommands", payload, timeout=30)
            done += 1
        except Exception as e:
            # One bad scope must not abort the rest of the menu.
            # Include Telegram's error body when we have it: a bare
            # "HTTP Error 400" hides the real cause (Issue 12: the
            # hyphenated command name failed every scope).
            detail = e
            if isinstance(e, urllib.error.HTTPError):
                try:
                    detail = "%s: %s" % (e, e.read().decode("utf-8", "replace")[:300])
                except Exception:
                    pass
            log.warning("setMyCommands failed for scope %s: %s", scope, detail)
    log.info("Bot menu set on %d/%d scopes", done, len(scopes))


MINIAPP_BASE_URL = os.environ.get("MINIAPP_BASE_URL", "")


def _load_bots():
    """Canonical bot registry (mcp/bots_registry.py, imported via
    MCP_DIR like shim_decide): BOTS_JSON inline, else BOTS_JSON_FILE.
    One schema for every consumer (mcp/bots.example.json); the daemon's
    old shim_url-only shape and the other legacy shapes are normalized.
    Defaults to a single example bot; configure your own bots there.
    """
    default = {
        "example-bot": {
            "display_name": "Example Bot",
            "shim_url": "http://127.0.0.1:8788",
            "username": "examplebot",
        }
    }
    try:
        import bots_registry
        return bots_registry.load_bots(default=default)
    except Exception as e:
        # A deployment whose MCP_DIR copy predates bots_registry.py must
        # keep running on the old parse rather than refuse to start.
        log.warning("bots_registry unavailable (%s); legacy BOTS_JSON "
                    "parse, copy mcp/bots_registry.py into MCP_DIR", e)
    raw = os.environ.get("BOTS_JSON", "")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict) and parsed:
                return {k: v for k, v in parsed.items()
                        if not str(k).startswith("_")} or default
        except Exception as e:
            log.warning("BOTS_JSON is not valid JSON, using example bot: %s", e)
    return default


BOTS = _load_bots()
MINIAPP_BOT_SLUGS = set(BOTS)
_BOT_DISPLAY_NAMES = {
    slug: (entry or {}).get("display_name", slug)
    for slug, entry in BOTS.items()
    if isinstance(entry, dict)
}
_SHIM_PORT_TO_BOT = {}
for _slug, _entry in BOTS.items():
    if isinstance(_entry, dict) and _entry.get("shim_url"):
        try:
            _port = str(urllib.parse.urlparse(_entry["shim_url"]).port or "")
            if _port:
                _SHIM_PORT_TO_BOT[_port] = _slug
        except Exception:
            pass
_USERNAME_TO_BOT = {
    (entry or {}).get("username", "").lower(): slug
    for slug, entry in BOTS.items()
    if isinstance(entry, dict) and entry.get("username")
}


def miniapp_url(chat=None):
    """Mini App URL for this daemon's bot, or None when the bot slug is unknown.

    chat (optional) is the Muse thread target to open; it is URL-encoded
    into ?chat= so a user coming from a notification lands in the right
    thread. The slug comes from _daemon_bot_name() (the bots/<slug> dir).
    """
    slug = _daemon_bot_name()
    if slug not in MINIAPP_BOT_SLUGS:
        return None
    if not MINIAPP_BASE_URL:
        return None
    url = "%s?bot=%s" % (MINIAPP_BASE_URL, slug)
    if chat:
        url += "&chat=" + urllib.parse.quote(str(chat), safe="")
    return url


def set_chat_menu_button():
    """Set the bot's menu button to open the Mini App. Best-effort: logs and returns False on failure, never raises (a missing menu button must not stop the daemon)."""
    url = miniapp_url()
    if not url:
        log.warning("Mini App menu button skipped: unknown bot slug %r", _daemon_bot_name())
        return False
    try:
        tg_call("setChatMenuButton",
                {"menu_button": {"type": "web_app", "text": "Chat",
                                 "web_app": {"url": url}}},
                timeout=30)
    except Exception as e:
        log.warning("setChatMenuButton failed: %s", e)
        return False
    log.info("Mini App menu button set for %s", _daemon_bot_name())
    return True


def miniapp_keyboard(chat=None):
    """Inline keyboard with one 'Open chat' web_app button, or None when the bot slug is unknown."""
    url = miniapp_url(chat)
    if not url:
        return None
    return {"inline_keyboard": [[{"text": "Open chat", "web_app": {"url": url}}]]}


def tg_download_file(file_id, suffix=None, attempts=3):
    """Download a Telegram file by file_id. Returns the local path.

    Retries the getFile + download up to `attempts` times: a Telegram-side
    timeout is transient and, unlike a Muse call, nothing has been sent
    yet, so retrying cannot double-send. Raises only after all attempts
    fail, so the media branch can tell a download failure from a Muse
    failure instead of mislabelling it.
    """
    last_exc = None
    for attempt in range(1, attempts + 1):
        local = None
        try:
            info = tg_call("getFile", {"file_id": file_id}, timeout=30)
            file_path = info["result"]["file_path"]
            url = f"{TG_FILE}/{file_path}"
            if suffix is None:
                suffix = os.path.splitext(file_path)[1] or ".bin"
            fd, local = tempfile.mkstemp(suffix=suffix, prefix="tgdl-")
            os.close(fd)
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=120) as resp, open(local, "wb") as f:
                f.write(resp.read())
            return local
        except Exception as e:
            if local is not None:
                try:
                    os.unlink(local)
                except OSError:
                    pass
            last_exc = e
            log.warning("tg_download_file attempt %d/%d failed: %s", attempt, attempts, e)
            if attempt < attempts:
                time.sleep(2 * attempt)
    raise last_exc


def _decode_to_pcm16k(path):
    """Decode an audio file to 16 kHz mono float32 PCM via ffmpeg.

    faster-whisper 1.2.1 decodes with PyAV and passes
    metadata_errors="ignore" to av.open, but installed PyAV 19.0.2
    rejects that kwarg (TypeError), so model.transcribe(path) fails
    on every file. Decoding here with ffmpeg and handing
    model.transcribe a numpy array skips its PyAV decode entirely.
    """
    import numpy

    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path,
         "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    if proc.returncode != 0 or not proc.stdout:
        raise RuntimeError("ffmpeg decode failed")
    return numpy.frombuffer(proc.stdout, dtype=numpy.float32)


def transcribe_voice(file_id):
    """Download a voice note and transcribe it. Returns the transcript text."""
    local = tg_download_file(file_id, ".ogg")
    try:
        model = get_whisper_model()
        audio = _decode_to_pcm16k(local)
        segments, _info = model.transcribe(audio, language="en")
        text = " ".join(seg.text for seg in segments).strip()
        return text
    finally:
        try:
            os.unlink(local)
        except OSError:
            pass


def _is_transient_error(e, include_http_500=False):
    """True if a Muse-call failure is safe to retry: the request never
    reached Muse, or the shim failed before producing a reply.

    Retry only HTTP 502/503/504 and connection-level failures
    (refused/reset/DNS — the request never got to Muse). Do NOT retry
    4xx errors (permanent), timeouts (the request may already have
    been accepted, so retrying could send the user's message twice),
    malformed responses (the shim answered, so Muse may already have
    processed the prompt), or anything else.
    (code review of the retry fix.)
    See _is_prompt_never_sent_timeout for the narrow "prompt did not appear" exception.

    HTTP 500 is NOT transient by default: a 500 may mean the shim
    accepted the prompt and failed mid-send, so retrying could
    duplicate it. Pass include_http_500=True ONLY for a cold start
    (browser was idle-down): there the 500 comes from driver.send
    throwing before the prompt is typed/submitted (composer not
    ready, sidebar not rendered), so the prompt never left the
    composer and retrying is safe. (Fix 2026-11-25: first DM after
    idle-close failed with HTTP 500 and was not retried.)
    """
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (502, 503, 504):
            return True
        if include_http_500 and e.code == 500:
            return True
        return False
    if isinstance(e, urllib.error.URLError):
        # urllib wraps the underlying socket error in URLError.reason.
        # A timeout reason means the request may already have been
        # accepted — never retry it. Refused/reset/DNS mean the
        # request never reached Muse.
        reason = getattr(e, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return False
        return isinstance(reason, (ConnectionError, socket.gaierror, OSError))
    if isinstance(e, (TimeoutError, socket.timeout)):
        return False
    if isinstance(e, (ConnectionError, http.client.RemoteDisconnected)):
        return True
    return False


def _is_prompt_never_sent_timeout(e):
    """True only when the driver's "prompt did not appear" error proves
    the prompt never left the composer, so a retry cannot double-send.

    Requires both: shim_error_reason(e) contains "prompt did not appear",
    and the failure is timeout-flavored: HTTP 502/504, TimeoutError /
    socket.timeout, or URLError whose reason is TimeoutError / socket.timeout.
    """
    try:
        reason = shim_error_reason(e)
    except Exception:
        return False
    if "prompt did not appear" not in reason:
        return False
    if isinstance(e, urllib.error.HTTPError) and e.code in (502, 504):
        return True
    if isinstance(e, (TimeoutError, socket.timeout)):
        return True
    if isinstance(e, urllib.error.URLError):
        r = getattr(e, "reason", None)
        return isinstance(r, (TimeoutError, socket.timeout))
    return False


def _muse_chat_unlocked(prompt, timeout=300, new_thread=False, chat=None, files=None, state=None, retries=2, return_bubbles=False):
    """Send a prompt to Muse via the MUSE_MCP shim, return the reply text.

    If the browser was idle-down, the driver relaunches it lazily on
    this call (cold start ~4-6 s). On success the state's browser_state
    is set back to "up" (the caller persists it with save_state).
    Narrow exception: if the driver reports "prompt did not appear in the
    transcript" (the prompt never left the composer), one extra retry is
    allowed even past the 60 s guard, because retrying cannot double-send.

    Retries transient failures only (HTTP 502/503/504, connection
    errors). 2026-11-16: the first call after an idle close failed
    fast with HTTP 502 "chat index 2 out of range" because the driver
    checks the sidebar chat list before it has populated on the fresh
    page load (driver._openChat now waits for the rows, and the daemon
    retry is defense-in-depth). A failure that took >= 60 s is a real
    reply attempt that failed late, so it is not retried, and neither
    are permanent errors, timeouts, or malformed responses — retrying
    those can duplicate the user's message. If the browser never
    becomes ready (wait_for_browser returns False) it gives up
    immediately instead of retrying. Only after all attempts fail does it
    raise (the caller then sends the error reply as a last resort).
    """
    _TURN_STATUS.update({"in_turn": True, "started_at": int(time.time())})
    url = f"{MUSE_SHIM_URL}/chat/completions"
    payload = {
        "model": "muse-spark-1.3",
        "messages": [{
            "role": "user",
            "content": prompt,
        }],
        "stream": False,
    }
    if files:
        payload["files"] = files
    if _is_placeholder_thread_target(chat):
        chat = None
        new_thread = True
    headers = {"Content-Type": "application/json"}
    if new_thread:
        headers["x-muse-thread"] = "new"
    if chat:
        headers["x-muse-chat"] = str(chat)
    data = json.dumps(payload).encode()
    last_exc = None
    prompt_retry_used = False  # Bug 4: one-shot "prompt did not appear" retry (see below)
    for attempt in range(retries + 1):
        started = time.time()
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                d = json.load(resp)
            if state is not None:
                state["browser_state"] = "up"
            _MUSE_STATUS.update({"ok": True, "error": None,
                                 "success_at": int(time.time())})
            _TURN_STATUS.update({"in_turn": False, "started_at": 0})
            content = d["choices"][0]["message"]["content"]
            if not return_bubbles:
                return content
            # Multi-bubble fix (2026-11-18): the shim carries every reply
            # bubble in d["messages"]; fall back to the single content
            # string when an older shim does not send it.
            bubbles = [str(b or "").strip() for b in (d.get("messages") or [])]
            bubbles = [b for b in bubbles if b]
            return bubbles or ([content] if content else [])
        except Exception as e:
            _MUSE_STATUS.update({"ok": False, "error": str(e)[:200],
                                 "error_at": int(time.time())})
            last_exc = e
            elapsed = time.time() - started
            # Cold start: if the browser was idle-down, a 500 is the
            # driver failing before the prompt was submitted, so it is
            # safe to retry (see _is_transient_error).
            # Narrow one-shot retry (Bug 4): "prompt did not appear"
            # proves the prompt never left the composer (driver DOM
            # check), so a retry cannot double-send. There is no
            # daemon-side reload endpoint and muse_close() must NOT
            # be substituted -- the already-live driver fix heals the
            # wedge on the next waitForComposer call; wait_for_browser
            # just waits for that healed browser.
            if _is_prompt_never_sent_timeout(e) and not prompt_retry_used:
                prompt_retry_used = True
                log.warning(
                    "Muse call failed with 'prompt did not appear' (attempt %d/%d, %.1fs): waiting for healed browser and retrying once",
                    attempt + 1, retries + 1, elapsed,
                )
                if not wait_for_browser(timeout=30):
                    _TURN_STATUS.update({"in_turn": False, "started_at": 0})
                    raise
                time.sleep(5 * (attempt + 1))
                continue
            cold = state is not None and state.get("browser_state") == "idle-down"
            if attempt >= retries or elapsed >= 60 or not _is_transient_error(e, include_http_500=cold):
                _TURN_STATUS.update({"in_turn": False, "started_at": 0})
                raise
            log.warning(
                "Muse call failed (attempt %d/%d, %.1fs): %s — waiting for browser and retrying",
                attempt + 1, retries + 1, elapsed, e,
            )
            if not wait_for_browser(timeout=30):
                # The browser never came up: retrying would only hit
                # the same failure, so give up now instead of looping
                # through the remaining attempts. The caller sends the
                # error reply as a last resort. (Code review, 2026-11-16.)
                log.warning(
                    "Browser did not become ready within 30s after attempt %d/%d; giving up",
                    attempt + 1, retries + 1,
                )
                _TURN_STATUS.update({"in_turn": False, "started_at": 0})
                raise
            time.sleep(5 * (attempt + 1))
    _TURN_STATUS.update({"in_turn": False, "started_at": 0})
    raise last_exc  # unreachable; keeps linters quiet


class TypingHeartbeat:
    """Honest typing indicator: refreshes only while the turn proves
    it is alive via heartbeat(). Starts when the turn actually starts
    (browser prompt submitted / native claim), never on receipt or
    while queued. If heartbeats stop (wedged wait, dead turn), the
    refresher exits and Telegram typing expires on its own (~5s).
    stop() on reply/failure/timeout ends refresh immediately."""

    def __init__(self, chat_id, refresh_s=4.0, stale_s=30.0):
        self.chat_id = chat_id
        self.refresh_s = refresh_s
        self.stale_s = stale_s
        self._stop = threading.Event()
        self._last_beat = 0.0
        self._thread = None
        self._lock = threading.Lock()

    def _send(self):
        try:
            tg_call("sendChatAction",
                    {"chat_id": self.chat_id, "action": "typing"},
                    timeout=15)
        except Exception:
            pass

    def start(self):
        if self.chat_id is None:
            return self
        with self._lock:
            self._last_beat = time.time()
        self._send()
        self._thread = threading.Thread(
            target=self._run, name="typing-heartbeat", daemon=True)
        self._thread.start()
        return self

    def heartbeat(self):
        with self._lock:
            self._last_beat = time.time()

    def alive(self):
        with self._lock:
            return (time.time() - self._last_beat) <= self.stale_s

    def _run(self):
        while not self._stop.wait(self.refresh_s):
            if self._stop.is_set() or not self.alive():
                return
            self._send()

    def stop(self):
        self._stop.set()
        thread = self._thread
        # Wait for any in-flight refresh to finish so no typing action
        # can land after stop() returns.
        if thread is not None and thread is not threading.current_thread():
            thread.join()


def muse_chat(prompt, timeout=300, new_thread=False, chat=None, files=None, state=None, retries=2):
    """Run one Muse turn at a time through the single shared browser."""
    with _MUSE_TURN_LOCK:
        return _muse_chat_unlocked(
            prompt, timeout=timeout, new_thread=new_thread, chat=chat,
            files=files, state=state, retries=retries,
        )


def muse_chat_bubbles(prompt, timeout=300, new_thread=False, chat=None, files=None, state=None, retries=2):
    """Like muse_chat, but return every reply bubble in order.

    Multi-bubble fix (2026-11-18): Muse can answer in 2+ bubbles and
    muse_chat only ever returned the last one, so earlier bubbles never
    reached Telegram. Callers that send to Telegram should use this and
    send each bubble as its own message.
    """
    with _MUSE_TURN_LOCK:
        return _muse_chat_unlocked(
            prompt, timeout=timeout, new_thread=new_thread, chat=chat,
            files=files, state=state, retries=retries, return_bubbles=True,
        )


def muse_send(prompt, new_thread=False, chat=None, files=None, state=None):
    """POST /v1/muse/send: send a prompt without waiting for the reply.

    Returns the send record ({before, userBefore, t0, threadUrl}). The
    reply is collected later with muse_wait(). Raises on failure.
    """
    if _is_placeholder_thread_target(chat):
        chat = None
        new_thread = True
    payload = {"prompt": prompt, "new_thread": bool(new_thread)}
    if chat is not None:
        payload["chat"] = chat
    if files:
        payload["files"] = files
    # Queued behind another bot turn (turn lock): wait, do not fail.
    data = muse_post("/muse/send", payload, timeout=900)
    if state is not None:
        state["browser_state"] = "up"
    return data


def muse_wait(timeout_sec=20):
    """POST /v1/muse/wait: wait up to timeout_sec for the pending reply.

    Returns the driver result ({reply, messages, timedOut, ...}). A
    timedOut result means the turn is still running; call again. Raises
    only when there is no pending turn or the shim itself fails.
    """
    return muse_post("/muse/wait", {"timeout_sec": timeout_sec},
                     timeout=timeout_sec + 30)


# Long-turn fix (2026-11-20): the driver only watches a turn for 240s,
# then returns the partial reply and the turn keeps running in the
# browser. A research turn takes ~20 min, so the old blocking
# muse_chat_bubbles call handed back an empty/partial reply and the
# real answer later died in the relay as an untrusted stale batch.
# Send once, then poll wait() in short bursts until the turn actually
# finishes, however long that takes.
_LONG_TURN_BUDGET_S = 45 * 60        # max wait for one turn (text turns, worker thread)
_LONG_TURN_POLL_S = 20               # each wait() watches this long (keeps relay reads under their 30s timeout)
_LONG_TURN_STILL_WORKING_S = 5 * 60  # tell the owner once that a long turn is still running
_LONG_TURN_PENDING_MAX_AGE_S = 2 * 60 * 60  # a pending-turn relay override older than this is dropped


def _relay_pending_turn_matches(state, chat_id, turn_token):
    """True when the relay pending-turn marker matches this turn's token."""
    if state is None or turn_token is None:
        return False
    marker = state.get("relay_pending_turn")
    if not isinstance(marker, dict):
        return False
    if marker.get("turn_token") != turn_token:
        return False
    marker_chat_id = marker.get("chat_id")
    if marker_chat_id is not None and chat_id is not None and marker_chat_id != int(chat_id):
        return False
    return True


# --- Telegram streaming partial bubbles (round 8, A+ design) --------------
# Env-gated TG_STREAM_BUBBLES=1, default off. Only real stable text is
# shown: stable-prefix holdback across two wait bursts, monotonic freeze,
# per-bubble messages, coalescing edit worker (429s never block the wait
# loop), authoritative final overwrite. See findings round8-streaming.
def _stream_bubbles_enabled():
    return os.environ.get("TG_STREAM_BUBBLES", "").strip().lower() in (
        "1", "true", "yes", "on")


def _common_prefix(a, b):
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return a[:i]


def _stable_shown(prev, cur, tail=120):
    """Text safe to show: common prefix of two bursts minus a tail
    holdback (final incomplete line or last `tail` chars, whichever
    removes more), so tool-status / mid-rewrite text stays hidden."""
    cp = _common_prefix(prev or "", cur or "")
    if not cp:
        return ""
    cut = len(cp) - tail
    nl = cp.rfind("\n")
    if nl >= 0:
        cut = min(cut, nl)
    if cut <= 0:
        return ""
    return cp[:cut]


def _retry_after_s(e):
    m = re.search(r"retry_after\D{0,4}(\d+)", str(e))
    return int(m.group(1)) if m else None


def _sanitize_activity(lines):
    """Activity text is untrusted: strip URLs/paths, cap, dedupe.
    Mirrors driver sanitizeActivity (defense in depth)."""
    out = []
    for raw in lines or []:
        s = str(raw or "").split("\n")[0].strip()
        s = re.sub(r"https?://\S+", "", s, flags=re.I)
        s = re.sub(r"(?:^|\s)(?:/[\w.-]+){2,}/?", " ", s)
        s = re.sub(r"\s+", " ", s).strip()[:120]
        if s and s not in out:
            out.append(s)
        if len(out) >= 3:
            break
    return out


def _open_in_claude_keyboard(thread_url):
    # Real threads only: a /thread/new placeholder button would open a
    # fresh empty thread, not this turn's chat.
    real = _real_thread_url(thread_url)
    if real:
        return {"inline_keyboard": [[
            {"text": "Open in Muse", "url": real}]]}
    return None


class ActivityStatus:
    """Browser-watch status message (round 9): ONE silent message per
    long turn, private chats only (activity text must not leak into
    groups), edited in place >=10s apart and only on change, deleted
    at turn end. Shows only real scraped activity or honest elapsed;
    never invents work. Screenshot deliberately not built: a viewport
    capture can contain other chats/secrets and bypasses text
    redaction (Apinex round-9 review, both models)."""

    def __init__(self, chat_id, thread_url=None):
        self.chat_id = chat_id
        self.thread_url = thread_url
        self.message_id = None
        self.last_text = None
        self.last_edit = 0.0
        self.enabled = (
            chat_id is not None and int(chat_id) > 0
            and os.environ.get("TG_ACTIVITY_STATUS", "1") != "0")

    def update(self, activity, elapsed_s, now=None):
        if not self.enabled or elapsed_s < float(
                os.environ.get("TG_ACTIVITY_MIN_S", "30")):
            return
        now = time.time() if now is None else now
        lines = _sanitize_activity(activity)
        text = "Working — %ds elapsed" % int(elapsed_s)
        if lines:
            text += "\n" + "\n".join("• " + s for s in lines)
        if text == self.last_text:
            return
        if self.message_id is not None and now - self.last_edit < float(
                os.environ.get("TG_ACTIVITY_EDIT_S", "10")):
            return
        try:
            if self.message_id is None:
                payload = {"chat_id": self.chat_id, "text": text,
                           "disable_notification": True}
                kb = _open_in_claude_keyboard(self.thread_url)
                if kb:
                    payload["reply_markup"] = kb
                r = tg_call("sendMessage", payload, timeout=15)
                self.message_id = ((r or {}).get("result") or {}).get(
                    "message_id")
            else:
                tg_call("editMessageText",
                        {"chat_id": self.chat_id,
                         "message_id": self.message_id, "text": text},
                        timeout=15)
            self.last_text = text
            self.last_edit = now
        except Exception as e:
            log.warning("activity status update failed: %s", e)

    def finish(self):
        if self.message_id is not None:
            try:
                tg_call("deleteMessage",
                        {"chat_id": self.chat_id,
                         "message_id": self.message_id}, timeout=15)
            except Exception:
                pass
            self.message_id = None


class StreamedReply:
    """One turn's streamed Telegram messages, keyed by bubble index."""

    def __init__(self, chat_id, reply_to_message_id=None, state=None,
                 turn_token=None, min_elapsed_s=8.0, min_chars=80,
                 edit_interval_s=2.5, cap_chars=3900):
        self.chat_id = chat_id
        self.reply_to = reply_to_message_id
        self.state = state
        self.turn_token = turn_token
        self.min_elapsed_s = float(os.environ.get(
            "TG_STREAM_MIN_S", min_elapsed_s))
        self.min_chars = int(os.environ.get(
            "TG_STREAM_MIN_CHARS", min_chars))
        self.edit_interval_s = float(os.environ.get(
            "TG_STREAM_EDIT_INTERVAL_S", edit_interval_s))
        self.cap_chars = cap_chars
        self.msgs = {}       # idx -> {message_id, shown, final}
        self.prev = {}       # idx -> last raw bubble text observed
        self.paused = False  # approval pending: freeze edits
        self.failed = False  # abandon streaming, final path reconciles
        self.last_edit_at = 0.0
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._pending = {}   # message_id -> (text, final, idx)
        self._worker = None
        self._stop_worker = False

    # -- persistence ---------------------------------------------------
    def snapshot(self):
        return [{"bubble_index": i, "message_id": m["message_id"],
                 "shown_len": len(m["shown"]), "final": bool(m["final"])}
                for i, m in sorted(self.msgs.items())]

    def _persist(self):
        if self.state is None:
            return
        try:
            with _STATE_LOCK:
                self.state["stream_turn"] = {
                    "turn_token": self.turn_token,
                    "chat_id": self.chat_id,
                    "streamed": self.snapshot(),
                }
                save_state(self.state)
        except Exception:
            log.exception("stream: persist failed")

    def has_messages(self):
        return bool(self.msgs)

    def actively_growing(self, now=None):
        return bool(self.msgs) and (now or time.time()) - self.last_edit_at <= 15

    # -- edit worker -----------------------------------------------------
    def _ensure_worker(self):
        if self._worker is None:
            self._worker = threading.Thread(
                target=self._edit_loop, name="stream-edit", daemon=True)
            self._worker.start()

    def _queue_edit(self, idx, text, final=False):
        m = self.msgs.get(idx)
        if not m:
            return
        with self._cond:
            self._pending[m["message_id"]] = (text, final, idx)
            self._cond.notify()
        self._ensure_worker()

    def _edit_loop(self):
        last = 0.0
        while True:
            with self._cond:
                while not self._pending and not self._stop_worker:
                    self._cond.wait(timeout=30)
                if self._stop_worker and not self._pending:
                    return
                items = list(self._pending.items())
                self._pending.clear()
            for message_id, (text, final, idx) in items:
                wait = self.edit_interval_s - (time.time() - last)
                if wait > 0 and not final:
                    time.sleep(wait)
                ok = self._edit_now(message_id, text)
                last = time.time()
                if ok:
                    with self._lock:
                        if idx in self.msgs:
                            self.msgs[idx]["shown"] = text
                            if final:
                                self.msgs[idx]["final"] = True
                        self.last_edit_at = last
                    self._persist()

    def _edit_now(self, message_id, text):
        for attempt in range(3):
            try:
                tg_call("editMessageText",
                        {"chat_id": self.chat_id,
                         "message_id": message_id, "text": text[:4000]},
                        timeout=30)
                return True
            except Exception as e:
                if "not modified" in str(e).lower():
                    return True
                ra = _retry_after_s(e)
                if ra is not None and attempt < 2:
                    time.sleep(ra + 1)
                    continue
                log.warning("stream: edit failed chat %s msg %s: %s",
                            self.chat_id, message_id, e)
                return False
        return False

    def flush(self, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._cond:
                if not self._pending:
                    return True
            time.sleep(0.05)
        return False

    def close(self):
        with self._cond:
            self._stop_worker = True
            self._cond.notify()

    # -- observation -----------------------------------------------------
    def observe(self, bubbles, elapsed_s, needs_approval=False):
        """Feed one timedOut burst's bubbles. Never raises."""
        try:
            self._observe(bubbles or [], elapsed_s, needs_approval)
        except Exception:
            log.exception("stream: observe failed; abandoning streaming")
            self.failed = True

    def _observe(self, bubbles, elapsed_s, needs_approval):
        if self.failed:
            return
        self.paused = bool(needs_approval)
        texts = [str(b or "").strip() for b in bubbles]
        # Bubble count grew: earlier bubbles are complete; final-edit
        # any streamed message for them to authoritative text.
        for idx in sorted(self.msgs):
            if idx < len(texts) - 1 and not self.msgs[idx]["final"] \
                    and texts[idx]:
                self._queue_edit(idx, texts[idx], final=True)
        if not texts or self.paused:
            self.prev = {i: t for i, t in enumerate(texts)}
            return
        idx = len(texts) - 1
        shown = _stable_shown(self.prev.get(idx, ""), texts[idx])
        self.prev = {i: t for i, t in enumerate(texts)}
        if elapsed_s < self.min_elapsed_s or len(shown) < self.min_chars:
            return
        shown = shown[:self.cap_chars]
        cur = self.msgs.get(idx)
        if cur is None:
            if idx in self.msgs:
                return
            self._send_first(idx, shown)
            return
        if cur["final"]:
            return
        # Monotonic freeze: only strict extension, meaningful growth.
        if shown.startswith(cur["shown"]) and \
                len(shown) - len(cur["shown"]) >= 40:
            self._queue_edit(idx, shown)

    def _send_first(self, idx, text):
        payload = {"chat_id": self.chat_id, "text": text[:4000],
                   "disable_notification": idx != 0}
        if idx == 0 and self.reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": self.reply_to,
                "allow_sending_without_reply": True}
        try:
            d = tg_call("sendMessage", payload, timeout=30)
        except Exception as e:
            log.warning("stream: first send failed chat %s: %s",
                        self.chat_id, e)
            self.failed = True
            return
        message_id = ((d or {}).get("result") or {}).get("message_id")
        if message_id is None:
            self.failed = True
            return
        with self._lock:
            self.msgs[idx] = {"message_id": message_id, "shown": text,
                              "final": False}
            self.last_edit_at = time.time()
        self._persist()
        log.info("stream: chat %s bubble %d partial sent (%d chars)",
                 self.chat_id, idx, len(text))

    # -- final reconciliation ---------------------------------------------
    def finalize(self, bubbles, sent_at_out=None):
        """Deliver final bubbles exactly once, editing streamed
        messages in place. Returns delivered texts (like
        send_muse_bubbles)."""
        texts = [str(b or "").strip() for b in (bubbles or [])
                 if str(b or "").strip()]
        self.flush()
        delivered = []
        for idx, text in enumerate(texts):
            m = self.msgs.get(idx)
            if m and not m["final"]:
                if self._edit_now(m["message_id"], text[:4000]):
                    m["shown"] = text[:4000]
                    m["final"] = True
                    delivered.append(text)
                    if sent_at_out is not None:
                        sent_at_out.append(time.time())
                    rest = text[4000:]
                    while rest:
                        chunk, rest = rest[:4000], rest[4000:]
                        send_reply(self.chat_id, chunk, notify=False)
                    continue
                # Edit failed: fall through to a fresh send so the
                # final text still lands exactly once visibly.
            elif m and m["final"]:
                delivered.append(text)
                if sent_at_out is not None:
                    sent_at_out.append(time.time())
                continue
            loud = idx == 0 and not self.msgs
            if send_reply(self.chat_id, text, notify=loud,
                          reply_to_message_id=self.reply_to if loud else None):
                delivered.append(text)
                if sent_at_out is not None:
                    sent_at_out.append(time.time())
        # Vanished bubbles: delete orphan streamed messages.
        for idx in sorted(self.msgs):
            if idx >= len(texts) and not self.msgs[idx]["final"]:
                try:
                    tg_call("deleteMessage",
                            {"chat_id": self.chat_id,
                             "message_id": self.msgs[idx]["message_id"]},
                            timeout=30)
                except Exception:
                    self._edit_now(self.msgs[idx]["message_id"],
                                   "(superseded)")
                self.msgs[idx]["final"] = True
        self._persist()
        self.close()
        return delivered


def deliver_bubbles(chat_id, bubbles, message_id=None, stream_out=None,
                    sent_at_out=None):
    """send_muse_bubbles, or streamed final reconciliation when this
    turn actually streamed partials."""
    streamer = (stream_out or {}).get("streamer")
    if streamer is not None and streamer.has_messages():
        return streamer.finalize(bubbles, sent_at_out=sent_at_out)
    if streamer is not None:
        streamer.close()
    return send_muse_bubbles(chat_id, bubbles, message_id,
                             sent_at_out=sent_at_out)


# A freshly provisioned Muse thread reports https://muse.ai/thread/new
# at send time; the real /thread/<uuid> URL only exists once the turn
# lands. Persisting the placeholder as the isolation mapping made every
# later turn target /thread/new again (endless new threads, then a
# chat-switch-confirm HTTP 500 on the voice path — live 2026-12-21).
# Only a /thread/<uuid> URL may ever be stored as a chat's thread.
_THREAD_UUID_RE = re.compile(
    r"^(https?://[^/]+)/thread/"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"(?:[/?#].*)?$", re.IGNORECASE)


def _real_thread_url(url):
    """Canonical /thread/<uuid> URL, or None for placeholders
    (/thread/new), bare app URLs, titles, and anything else."""
    if not isinstance(url, str):
        return None
    m = _THREAD_UUID_RE.match(url.strip())
    if not m:
        return None
    return "%s/thread/%s" % (m.group(1), m.group(2).lower())


def _is_placeholder_thread_target(chat):
    """True for a thread URL that is not a real thread (e.g. /thread/new).
    Titles/indexes are not placeholders; they are explicit user targets."""
    return (isinstance(chat, str) and "/thread/" in chat
            and _real_thread_url(chat) is None)


def _capture_dedicated_thread(state, chat_id, route_key, candidate,
                              expected=None):
    """Persist candidate as chat_id's dedicated thread iff it is a real
    /thread/<uuid> URL. Returns the real URL or None. A real URL that
    differs from a real expected target fails loud (wrong-thread landing
    must never be read or stored); a placeholder candidate is refused
    quietly so the wait loop can capture the landed URL later."""
    real = _real_thread_url(candidate)
    if real is None:
        return None
    expected_real = _real_thread_url(expected)
    if expected_real and expected_real != real:
        raise RuntimeError(
            "isolation: prompt for chat %s landed on %s, expected %s"
            % (chat_id, real, expected_real))
    if state is None or chat_id is None:
        return real
    with _STATE_LOCK:
        entry = _chat_thread_entry(
            state, chat_id, {"key": route_key} if route_key else None)
        if entry.get("chat") != real or entry.get("new_thread"):
            entry["chat"] = real
            entry["new_thread"] = False
            save_state(state)
            log.info("isolation: chat %s -> dedicated thread %s",
                     route_key or chat_id, real)
    return real


def muse_turn_bubbles(prompt, new_thread=False, chat=None, files=None, state=None, chat_id=None, budget_s=_LONG_TURN_BUDGET_S, turn_token=None, route_key=None, stream_out=None, reply_to_message_id=None):
    """Send a prompt and wait for the full reply (serialized: one turn at a time on the shared browser)."""
    with _MUSE_TURN_LOCK:
        # The live path previously never touched the flag; keep /status accurate while this turn runs.
        _TURN_STATUS.update({"in_turn": True, "started_at": int(time.time())})
        try:
            try:
                return _muse_turn_bubbles_unlocked(prompt, new_thread=new_thread, chat=chat, files=files, state=state, chat_id=chat_id, budget_s=budget_s, turn_token=turn_token, route_key=route_key, stream_out=stream_out, reply_to_message_id=reply_to_message_id)
            except Exception as e:
                # Dead dedicated thread discovered in wait (submit landed,
                # SPA redirected to main, reply unreadable there): clear
                # mapping and resend once into a fresh dedicated thread.
                # The dead thread is inaccessible, so no duplicate reply
                # can surface. Never fall back to ambient/main.
                if "dedicated thread dead" not in str(e).lower() or state is None or chat_id is None:
                    raise
                log.warning("isolation: dedicated thread dead for chat %s; provisioning fresh and resending", chat_id)
                with _STATE_LOCK:
                    _e = _chat_thread_entry(state, chat_id, {"key": route_key} if route_key else None)
                    _e["chat"] = None
                    _e["new_thread"] = True
                    save_state(state)
                return _muse_turn_bubbles_unlocked(prompt, new_thread=True, chat=None, files=files, state=state, chat_id=chat_id, budget_s=budget_s, turn_token=turn_token, route_key=route_key, stream_out=stream_out, reply_to_message_id=reply_to_message_id)
        finally:
            _TURN_STATUS.update({"in_turn": False, "started_at": 0})


def _muse_turn_bubbles_unlocked(prompt, new_thread=False, chat=None, files=None, state=None, chat_id=None, budget_s=_LONG_TURN_BUDGET_S, turn_token=None, route_key=None, stream_out=None, reply_to_message_id=None):
    """Send a prompt and wait for the full reply, however long the turn takes.

    Returns (bubbles, completed). On completion bubbles holds every reply
    bubble in order. When the budget runs out first, a still-working note
    is sent to chat_id (if given), a pending-turn marker is left in state
    so the relay delivers the reply when it lands, and ([], False) is
    returned. Raises on send/wait failure (the caller sends the error
    reply as before).
    """
    # Placeholder target (legacy /thread/new mapping, or a caller that
    # captured the send-time URL): never chat-switch against it —
    # provision once and capture the real landed thread id below.
    if _is_placeholder_thread_target(chat):
        log.warning("isolation: placeholder thread target %s for chat %s; "
                    "provisioning a dedicated thread instead", chat, chat_id)
        chat = None
        new_thread = True
    # Isolation re-resolve at send time (turns are serialized, so a
    # provisioning first turn has captured its thread by now): a mapped
    # chat always targets its dedicated thread; an unmapped chat always
    # provisions a new one. Ambient/main is never a valid target.
    if state is not None and chat_id is not None and not new_thread and chat is None:
        with _STATE_LOCK:
            _e = _chat_thread_entry(state, chat_id, {"key": route_key} if route_key else None)
            if _real_thread_url(_e.get("chat")):
                chat = _real_thread_url(_e["chat"])
            else:
                new_thread = True
    # Retry transient send failures (same policy as _muse_chat_unlocked): a
    # 502/503/504 or connection error on the first send (e.g. cold browser
    # after idle-down) must not fail the whole turn. _is_transient_error
    # never retries timeouts/4xx, so a request that may already have been
    # accepted is never sent twice.
    send = None
    for _attempt in range(3):
        try:
            send = muse_send(prompt, new_thread=new_thread, chat=chat, files=files, state=state)
        except Exception as e:
            # Deleted dedicated thread: clear mapping, provision fresh
            # once — never fall back to ambient/main.
            if isinstance(chat, str) and chat.startswith("http") and _attempt == 0 and \
                    any(w in str(e).lower() for w in ("404", "not found", "no such", "deleted",
                        "dedicated thread dead", "landed on wrong thread before submit")):
                # Wrong-thread-before-submit after the driver's 3 bounded
                # attempts = the mapped thread itself redirects to main
                # (dead thread, live 2026-12-22 thread 66a0; healthy
                # threads stay put). Provision fresh, never ambient.
                log.warning("isolation: dedicated thread gone for chat %s; provisioning fresh", chat_id)
                if state is not None and chat_id is not None:
                    with _STATE_LOCK:
                        _e = _chat_thread_entry(state, chat_id, {"key": route_key} if route_key else None)
                        _e["chat"] = None
                        _e["new_thread"] = True
                        save_state(state)
                chat = None
                new_thread = True
                continue
            # Cold start: if the browser was idle-down, a 500 is the
            # driver failing before the prompt was submitted, so it is
            # safe to retry (see _is_transient_error).
            cold = state is not None and state.get("browser_state") == "idle-down"
            if _attempt >= 2 or not _is_transient_error(e, include_http_500=cold):
                _MUSE_STATUS.update({"ok": False, "error": str(e)[:200],
                                     "error_at": int(time.time())})
                raise
            log.warning("muse_send failed (attempt %d/3): %s -- waiting for browser and retrying",
                        _attempt + 1, e)
            if not wait_for_browser(timeout=30):
                raise
            time.sleep(5 * (_attempt + 1))
            continue
        if not (isinstance(send, dict) and send.get("sent") is False):
            break
        # sent:false means the prompt never left the composer (cold browser:
        # Lexical editor visible but not yet interactive). Nothing was
        # submitted, so retrying cannot duplicate the user's message.
        if _attempt >= 2:
            break
        log.warning("muse_send returned sent:false (attempt %d/3) -- waiting for browser and retrying",
                    _attempt + 1)
        if not wait_for_browser(timeout=30):
            break
        time.sleep(5 * (_attempt + 1))
    thread_url = (send or {}).get("threadUrl") if isinstance(send, dict) else None
    # Isolation capture/assert: record the dedicated thread for this
    # Telegram chat, and fail loud if a mapped chat's prompt landed on
    # a different real thread (never read/deliver another chat's reply).
    # A provisioning send reports /thread/new here — that placeholder is
    # NEVER persisted; _muse_wait_loop captures the real landed
    # /thread/<uuid> from the wait result as the turn progresses.
    if state is not None and chat_id is not None and thread_url:
        captured = _capture_dedicated_thread(
            state, chat_id, route_key, thread_url, expected=chat)
        if captured:
            thread_url = captured
        elif _real_thread_url(chat):
            # Mapped chat, send-time URL not yet the real thread (page
            # still navigating): keep the known-good target for the
            # wait loop's pending/activity bookkeeping.
            thread_url = _real_thread_url(chat)
        else:
            log.info("isolation: send-time thread URL %s for chat %s is "
                     "not a real thread yet; capturing landed URL in wait",
                     thread_url, chat_id)
    if isinstance(send, dict) and send.get("sent") is False:
        # The prompt never left the composer (e.g. a cold browser + new
        # thread where typing went nowhere). All 3 send attempts exhausted.
        _MUSE_STATUS.update({"ok": False, "error": "prompt was not submitted",
                             "error_at": int(time.time())})
        raise RuntimeError("prompt was not submitted — the composer never took the text")
    started = time.time()
    noted = False
    streamer = None
    if stream_out is not None and chat_id is not None and _stream_bubbles_enabled():
        streamer = StreamedReply(chat_id, reply_to_message_id,
                                 state=state, turn_token=turn_token)
        stream_out["streamer"] = streamer
    # Typing starts only now: prompt submitted, turn actually running.
    typing = TypingHeartbeat(chat_id).start()
    try:
        bubbles, completed = _muse_wait_loop(
            prompt, send, thread_url, started,
            state, chat_id, budget_s, turn_token,
            typing, streamer=streamer, route_key=route_key,
            expected_chat=chat)
    finally:
        typing.stop()
    # Last-resort capture: turn completed but no wait burst ever carried
    # a real thread URL (older shim). The turn lock is still held, so
    # the browser is still on this turn's thread — query its current
    # URL from shim health and capture iff it is a real thread. Never
    # persist a placeholder; if this also fails the entry stays
    # unmapped and the next turn provisions again rather than targeting
    # /thread/new.
    if completed and state is not None and chat_id is not None:
        with _STATE_LOCK:
            _e = _chat_thread_entry(
                state, chat_id, {"key": route_key} if route_key else None)
            _mapped = _real_thread_url(_e.get("chat"))
        if not _mapped:
            try:
                _capture_dedicated_thread(
                    state, chat_id, route_key,
                    (muse_health(timeout=10) or {}).get("url"),
                    expected=chat)
            except Exception as e:
                log.warning("isolation: health-URL capture failed for "
                            "chat %s: %s", chat_id, e)
    return bubbles, completed


def _muse_wait_loop(prompt, send, thread_url, started, state, chat_id,
                    budget_s, turn_token, typing, streamer=None,
                    route_key=None, expected_chat=None):
    noted = False
    prompt_confirmed = False
    typing_on = True
    approval_surfaced = False
    status = ActivityStatus(chat_id, thread_url)
    while True:
        typing.heartbeat()
        # Burst schedule (round 8 A+): 20s bursts until the prompt is
        # evidently landed (first non-empty messages / needsApproval),
        # so prompt-not-seen miss accounting keeps its ~60s calibration;
        # then short bursts feed streaming and free the serial queue
        # for approve/deny between bursts.
        burst_s = _LONG_TURN_POLL_S
        if streamer is not None and prompt_confirmed:
            burst_s = float(os.environ.get("TG_STREAM_BURST_S", "2"))
        try:
            r = muse_wait(timeout_sec=burst_s)
        except Exception as e:
            _MUSE_STATUS.update({"ok": False, "error": str(e)[:200],
                                 "error_at": int(time.time())})
            if state is not None:
                state["relay_pending_turn"] = {
                    "turn_token": turn_token,
                    "thread_url": _real_thread_url(thread_url) or _real_thread_url(state.get("relay_thread_url")),
                    "since": int(started),
                }
                if chat_id is not None:
                    state["relay_pending_turn"]["chat_id"] = int(chat_id)
                save_state(state)
            log.warning("muse_wait transport failed but turn may be live: left relay_pending_turn so a late reply is delivered")
            status.finish()
            raise
        # Capture the landed dedicated thread as soon as any wait burst
        # carries a real /thread/<uuid> (provisioning turns start on
        # /thread/new; the UUID appears once the turn lands). Wrong-
        # thread landing fails loud via _capture_dedicated_thread.
        if isinstance(r, dict) and r.get("threadUrl"):
            try:
                _landed = _capture_dedicated_thread(
                    state, chat_id, route_key, r.get("threadUrl"),
                    expected=expected_chat or thread_url)
            except Exception:
                status.finish()
                raise
            if _landed:
                thread_url = _landed
        if isinstance(r, dict) and r.get("error") and not r.get("reply") and not r.get("messages"):
            err = str(r.get("error"))
            _MUSE_STATUS.update({"ok": False, "error": err[:200],
                                 "error_at": int(time.time())})
            if "prompt did not appear" in err and state is not None:
                # 2026-11-30 (16:22 UTC): the prompt HAD landed and
                # Muse answered it — the driver just could not see the
                # prompt mount in time. The reply may still arrive: leave
                # a pending-turn marker so the relay delivers it instead
                # of dropping it as a stale batch / skipping it as
                # browser-origin. The sorry fallback below still goes
                # out, so the user is never left waiting on a reply that
                # never comes; a late real reply arriving as well is
                # strictly better than losing it.
                state["relay_pending_turn"] = {
                    "turn_token": turn_token,
                    "thread_url": _real_thread_url(thread_url) or _real_thread_url(state.get("relay_thread_url")),
                    "since": int(started),
                }
                if chat_id is not None:
                    state["relay_pending_turn"]["chat_id"] = int(chat_id)
                save_state(state)
                log.warning("prompt-not-seen but turn may be live: left relay_pending_turn so a late reply is delivered")
            status.finish()
            raise RuntimeError(err)
        bubbles = [str(b or "").strip() for b in ((r or {}).get("messages") or [])]
        bubbles = [b for b in bubbles if b]
        needs_approval = bool(isinstance(r, dict) and r.get("needsApproval"))
        if bubbles or needs_approval:
            prompt_confirmed = True
        if streamer is not None and isinstance(r, dict) and r.get("timedOut"):
            streamer.observe(bubbles, time.time() - started,
                             needs_approval=needs_approval)
            # Typing honesty: edits are proof of work; stop typing
            # while streaming grows or an approval waits on the user,
            # resume if the stream freezes >15s mid-turn.
            if needs_approval or streamer.actively_growing():
                if typing_on:
                    typing.stop(); typing_on = False
            elif not typing_on:
                typing = TypingHeartbeat(chat_id).start(); typing_on = True
        if isinstance(r, dict) and r.get("timedOut"):
            # Browser-watch (round 9): real activity or honest elapsed,
            # one silent edited status message, private chats only.
            status.update(r.get("activity"), time.time() - started)
            # Mid-turn approval: surface now, not at turn end. Note
            # dedupe in check_approval_note stops the turn-end re-send.
            if needs_approval and not approval_surfaced and chat_id is not None:
                approval_surfaced = True
                try:
                    check_approval_note(chat_id)
                except Exception as e:
                    log.warning("mid-turn approval note failed: %s", e)
        if not (isinstance(r, dict) and r.get("timedOut")):
            # Turn finished (or is waiting on an approval card, which the
            # caller surfaces with check_approval_note as before).
            if state is not None:
                state.pop("relay_pending_turn", None)
            _MUSE_STATUS.update({"ok": True, "error": None,
                                 "success_at": int(time.time())})
            typing.stop()
            status.finish()
            return bubbles, True
        elapsed = time.time() - started
        if elapsed >= budget_s:
            if state is not None:
                state["relay_pending_turn"] = {
                    "turn_token": turn_token,
                    "thread_url": _real_thread_url(thread_url) or _real_thread_url(state.get("relay_thread_url")),
                    "since": int(started),
                }
                if chat_id is not None:
                    state["relay_pending_turn"]["chat_id"] = int(chat_id)
                if streamer is not None and streamer.has_messages():
                    state["relay_pending_turn"]["streamed"] = streamer.snapshot()
                save_state(state)
            if chat_id is not None and not noted:
                try:
                    send_reply(chat_id, "Still working on this one — it's taking a while. I'll send the reply here when it's done.",
                               notify=not (streamer is not None and streamer.has_messages()))
                except Exception as e:
                    log.warning("still-working note failed: %s", e)
            typing.stop()
            status.finish()
            return [], False
        if chat_id is not None and not noted and elapsed >= _LONG_TURN_STILL_WORKING_S:
            noted = True
            try:
                send_reply(chat_id, "Still working on this one — it's taking a while. I'll send the reply here when it's done.")
            except Exception as e:
                log.warning("still-working note failed: %s", e)


def muse_get(path, timeout=60):
    """GET a shim endpoint, return the parsed JSON."""
    url = f"{MUSE_SHIM_URL}{path}"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def muse_post(path, payload, timeout=300):
    """POST JSON to a shim endpoint, return the parsed JSON."""
    url = f"{MUSE_SHIM_URL}{path}"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def shim_error_reason(e):
    """Best-effort reason from a shim failure: prefer the JSON error
    message the shim returned over the bare HTTP status line, so the
    user sees e.g. 'no matching approve button ... (buttons: ...)'
    instead of 'HTTP Error 500: Internal Server Error'."""
    body = b""
    try:
        if hasattr(e, "read"):
            body = e.read() or b""
    except Exception:
        body = b""
    if body:
        try:
            msg = (json.loads(body) or {}).get("error", {}).get("message")
            if msg:
                return str(msg)
        except Exception:
            pass
    return str(e)


def muse_health(timeout=15):
    """GET the shim's root /health endpoint, return the parsed JSON.

    /health lives at the shim root, NOT under /v1 — MUSE_SHIM_URL
    points at the /v1 base, so muse_get("/health") would hit
    /v1/health and 404. (That is also why /status used to report
    "health check failed".) Strip a trailing /v1 before appending.
    """
    base = MUSE_SHIM_URL[:-3] if MUSE_SHIM_URL.endswith("/v1") else MUSE_SHIM_URL
    req = urllib.request.Request(base + "/health")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def wait_for_browser(timeout=30):
    """Poll the shim /health until the Muse browser is running.

    Returns True if the browser is up, False on timeout or error.
    The bound is real: each health probe gets at most the time left
    in the budget, so the call never runs past timeout by a probe.
    Used before retrying a Muse call that failed while the browser
    was (re)starting after an idle close. Never raises.
    """
    deadline = time.time() + timeout
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        try:
            h = muse_health(timeout=min(10, remaining))
            if h.get("browserRunning"):
                return True
        except Exception:
            pass
        remaining = deadline - time.time()
        if remaining <= 0:
            return False
        time.sleep(min(2, remaining))


def muse_close(timeout=60):
    """Ask the shim to close the Muse browser. Returns the parsed JSON.

    Only the Chrome process stops; the shim HTTP server keeps running,
    and the driver relaunches the browser lazily on the next prompt.
    """
    url = f"{MUSE_SHIM_URL}/muse/close"
    req = urllib.request.Request(
        url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def note_browser_up(state):
    """Record that the Muse browser is up (after a successful Muse call).

    Only saves when the value changes, so a steady stream of messages
    does not rewrite state.json on every turn.
    """
    if state.get("browser_state") != "up":
        state["browser_state"] = "up"
        save_state(state)


_TURN_FUTURES = []  # futures for turns submitted to _TURN_EXECUTOR; pruned on each main-loop pass


def _turn_done_callback(future):
    """Surface worker-thread exceptions instead of swallowing them.

    D5 fix 2026-11-30: a worker that dies outside process_text_turn's
    own try/except (previously: log + status only, user heard nothing)
    now also gets a last-resort fallback reply in the originating chat
    (chat_id attached to the future at submit time). process_text_turn
    already sends its own fallback on the covered paths, so this only
    fires for escapes — a duplicate error note in that exotic case is
    better than silence.
    """
    try:
        exc = future.exception()
    except Exception as e:
        log.error("text turn worker died: %s", e)
        _MUSE_STATUS.update({"ok": False, "error": str(e)[:200],
                             "error_at": int(time.time())})
        _TURN_STATUS.update({"in_turn": False, "started_at": 0})
        return
    if exc is not None:
        log.error("text turn worker died: %s", exc)
        _MUSE_STATUS.update({"ok": False, "error": str(exc)[:200],
                             "error_at": int(time.time())})
        _TURN_STATUS.update({"in_turn": False, "started_at": 0})
        chat_id = getattr(future, "_tg_chat_id", None)
        if chat_id is not None:
            try:
                send_reply(chat_id, "Sorry — that turn failed before I could reply. Try again in a moment.")
            except Exception as e2:
                log.error("turn-failure fallback reply failed: %s", e2)


def _turn_in_flight():
    """True while any submitted turn is still running in _TURN_EXECUTOR."""
    _TURN_FUTURES[:] = [f for f in _TURN_FUTURES if not f.done()]
    return bool(_TURN_FUTURES)


def _miniapp_bot_slug():
    """This daemon's canonical Mini App / shim slug."""
    return _daemon_bot_name()


# Mini App idle activity (2026-11-30 fix): the daemon's last_activity only
# moves on Telegram updates it handles and on its own turns, but the Mini
# App drives the SAME shim/browser directly (tg_stream / tg_miniapp on the
# shared MCP server, port 8443), bypassing the daemon entirely. On
# 2026-11-30 14:39-14:43 UTC a Mini App stream (JLZxbBKtWUa8vPaE4c_Q1A)
# was killed mid-reply because the daemon's clock said idle 603s while
# the stream was live ("locator.evaluateAll: Target page, context or
# browser has been closed"). Two daemon-side signals close that gap;
# neither needs a shim or MCP change:
#   1. Session-token files: tg_stream mints one file per Mini App login
#      in TG_SESSION_TOKEN_DIR and rewrites it (created=now, so mtime
#      moves) on every authenticated Mini App request. The newest mtime
#      for this bot is a lower bound on recent Mini App activity.
#   2. GET /tg-stream-active on the MCP: the definitive answer while a
#      stream is live. Needed because a healthy stream holds ONE long SSE
#      fetch and makes no new request for minutes, so its token can go
#      stale (layer 1 alone would still kill a >10 min stream). It needs
#      a session token, read from the token files on disk (same host,
#      same owner, same uid; the value is never logged).
# Both layers fail toward the OLD behaviour when unavailable (no dir, no
# token, MCP unreachable): the browser may then close under a stream
# exactly as before, never the reverse. The idle close itself is only
# ever skipped, never forced, by these signals.
TG_SESSION_TOKEN_DIR = os.environ.get("TG_SESSION_TOKEN_DIR", "")
TG_MCP_BASE_URL = os.environ.get(
    "TG_MCP_BASE_URL",
    MINIAPP_BASE_URL[:-len("/tg-app")] if MINIAPP_BASE_URL.endswith("/tg-app")
    else MINIAPP_BASE_URL)
# "0" disables only layer 2 (the /tg-stream-active probe); layer 1 still
# counts token recency. Useful if the MCP probe ever misbehaves on deploy.
TG_STREAM_ACTIVE_CHECK = os.environ.get("TG_STREAM_ACTIVE_CHECK", "1") != "0"
# tg_stream.SESSION_TTL_SECONDS: a token older than this is expired (its
# next resolve deletes it) and owns no live stream.
_MINIAPP_TOKEN_TTL_S = 1800
_MINIAPP_TOKEN_WARNED = False


def _miniapp_session_tokens():
    """[(mtime, token)] for this bot's session-token files, newest first.

    Never raises; never logs token values. Returns [] when the directory
    is missing/unreadable or no token belongs to this bot (e.g. the
    daemon runs as a different user than the MCP server — then Mini App
    activity stays invisible to the idle timer, as before).
    """
    global _MINIAPP_TOKEN_WARNED
    slug = _miniapp_bot_slug()
    try:
        names = os.listdir(TG_SESSION_TOKEN_DIR)
    except OSError as e:
        if not _MINIAPP_TOKEN_WARNED:
            _MINIAPP_TOKEN_WARNED = True
            log.warning("Mini App idle check: cannot list session-token dir %s "
                        "(%s); Mini App activity is invisible to the idle timer",
                        TG_SESSION_TOKEN_DIR, e)
        return []
    out = []
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(TG_SESSION_TOKEN_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                rec = json.load(f)
            mtime = os.path.getmtime(path)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("bot") != slug:
            continue
        out.append((mtime, name[:-len(".json")]))
    out.sort(reverse=True)
    return out


def miniapp_last_activity():
    """Newest Mini App activity time for this bot (session-token mtime),
    or None when no token file for this bot is readable. Never raises."""
    try:
        toks = _miniapp_session_tokens()
    except Exception:
        return None
    return toks[0][0] if toks else None


def _mcp_stream_active_query(token, timeout, base_hint=None):
    """Ask one MCP base for /tg-stream-active with this session token.

    Returns (base, active): base is the base URL that answered (or None
    when no base could be reached at all); active is True/False on a
    definitive answer, None when this token got no answer (e.g. 403:
    expired/wrong token — the caller should try another token on the
    same base). Never raises. Never logs the token.
    Bases are tried in order: the configured public base first (same
    origin the Mini App itself uses), then loopback https (unverified:
    the MCP cert is for the public name) and plain loopback http, in
    case TLS terminates in front of uvicorn. Computed here, not at
    import, so tests can point TG_MCP_BASE_URL at a fake server.
    """
    bases = []
    for b in (TG_MCP_BASE_URL, "https://127.0.0.1:8443", "http://127.0.0.1:8443"):
        if b and b not in bases:
            bases.append(b)
    if base_hint:
        bases = [base_hint] + [b for b in bases if b != base_hint]
    for base in bases:
        url = base.rstrip("/") + "/tg-stream-active?token=" + urllib.parse.quote(token)
        req = urllib.request.Request(url, headers={"User-Agent": "telegram-daemon/idle-check"})
        try:
            if base.startswith("https://127.0.0.1"):
                ctx = ssl._create_unverified_context()
                with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                    data = json.load(resp)
            else:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                e.close()
            except Exception:
                pass
            return (base, None)  # MCP answered; this token just got no answer
        except Exception:
            continue  # base unreachable; try the next
        if isinstance(data, dict) and data.get("status") == "ok":
            return (base, bool(data.get("active")))
        return (base, None)
    return (None, None)


def miniapp_stream_active(timeout=5):
    """True if this bot has a live Mini App stream, False if the MCP says
    none is active, None when it cannot be determined (no token, MCP
    unreachable, unexpected response). Never raises.

    NOTE: asking resolves the session token, which rewrites its `created`
    and so extends that session's 1800s TTL. The probe only runs on the
    idle-close path (daemon already idle past the timeout), so at most
    ~once per idle cycle while no stream is live, and once per poll while
    one is — i.e. it keeps a session alive only while the daemon is
    actively wondering whether to kill the browser under it.
    """
    if not TG_STREAM_ACTIVE_CHECK:
        return None
    try:
        toks = _miniapp_session_tokens()
    except Exception:
        return None
    now = time.time()
    fresh = [tok for mtime, tok in toks if now - mtime < _MINIAPP_TOKEN_TTL_S][:3]
    base_hint = None
    for token in fresh:
        base_hint, active = _mcp_stream_active_query(token, timeout, base_hint)
        if active is not None:
            return active
        if base_hint is None:
            return None  # no MCP base reachable at all; more tokens won't help
        # Token rejected by a reachable MCP; try the next token, same base.
    return None


def maybe_idle_close(state, last_activity):
    """Close the Muse browser if the daemon has been idle too long.

    Returns True if the browser was closed. Never raises: on any
    failure it logs and leaves the browser alone (the next loop
    iteration retries). The /health probe does not launch the browser,
    so this check is safe to run while the browser is already down.

    Mini App fix 2026-11-30: `last_activity` only tracks the daemon's
    own Telegram turns, so a Mini App stream driving the same browser
    directly used to look idle. The effective idle clock is now
    max(last_activity, newest Mini App session-token time), and a live
    stream (via /tg-stream-active) blocks the close outright — a
    healthy stream holds one long SSE fetch and makes no new request
    for minutes, so token recency alone cannot prove it finished.
    """
    if MUSE_IDLE_TIMEOUT <= 0:
        return False
    miniapp_ts = miniapp_last_activity()
    effective_activity = last_activity
    if miniapp_ts is not None and miniapp_ts > effective_activity:
        effective_activity = miniapp_ts
    idle_for = time.time() - effective_activity
    if idle_for < MUSE_IDLE_TIMEOUT:
        return False
    if miniapp_stream_active() is True:
        log.info("Mini App stream active, skipping idle close (daemon idle %ds)",
                 int(idle_for))
        return False
    try:
        h = muse_health(timeout=15)
    except Exception as e:
        log.warning("Idle check: /health failed (%s), skipping close", e)
        return False
    if not h.get("browserRunning"):
        # Already down (e.g. closed by a previous check, or crashed).
        # Record it so /status is accurate, but do not call close again.
        if state.get("browser_state") != "idle-down":
            state["browser_state"] = "idle-down"
            save_state(state)
        return False
    log.info("Idle for %ds (> %ds), closing Muse browser", int(idle_for), MUSE_IDLE_TIMEOUT)
    try:
        r = muse_close()
        log.info("Idle close: %s", r)
    except Exception as e:
        log.warning("Idle close failed: %s", e)
        return False
    state["browser_state"] = "idle-down"
    save_state(state)
    return True


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
            return {
                "offset": st.get("offset", 0),
                "chat_threads": st.get("chat_threads") if isinstance(st.get("chat_threads"), dict) else {},
                "voice_on": st.get("voice_on", False),
                "voice_name": st.get("voice_name", "Helio"),
                "browser_state": st.get("browser_state", "up"),
                "relay_suppress": st.get("relay_suppress", []),
                "relay_forwarded": st.get("relay_forwarded", []),
                "sent_media_urls": st.get("sent_media_urls"),
                "relay_thread_url": st.get("relay_thread_url"),
                "relay_failures": st.get("relay_failures", 0),
                "relay_last_ok_at": st.get("relay_last_ok_at", 0),
                # D2 fix 2026-11-30: relay_pending_turn MUST survive a
                # restart or a long turn that outlived its budget loses
                # its reply for good (load_state used to drop it).
                "relay_pending_turn": st.get("relay_pending_turn") if isinstance(st.get("relay_pending_turn"), dict) else None,
            }
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return {"offset": 0, "chat_threads": {},
                "voice_on": False, "voice_name": "Helio", "browser_state": "up",
                "relay_suppress": [], "relay_forwarded": [], "sent_media_urls": None,
                "relay_thread_url": None, "relay_failures": 0,
                "relay_last_ok_at": 0, "relay_pending_turn": None}


def save_state(state):
    # Round 4: worker threads mutate `state` without _STATE_LOCK (e.g.
    # _muse_turn_bubbles_unlocked sets relay_pending_turn, the main
    # thread mutates relay keys), while json.dump(state) used to run
    # under the lock — a mutation mid-dump raised RuntimeError
    # ("dictionary changed size during iteration") and aborted the
    # turn (or killed the daemon from the relay). Snapshot under the
    # lock, then write the snapshot outside it.
    with _STATE_LOCK:
        snapshot = copy.deepcopy(state)
    _state_dir = os.path.dirname(STATE_FILE)
    if _state_dir:
        os.makedirs(_state_dir, exist_ok=True)
    tmp = STATE_FILE + ".tmp.%d" % threading.get_ident()  # per-thread: concurrent savers must not share a tmp path
    with open(tmp, "w") as f:
        json.dump(snapshot, f)
    os.replace(tmp, STATE_FILE)


def _route_meta(update):
    """Isolation routing identity for one Telegram update.

    Key = chat_id, plus :topic_id for supergroup topics, so every DM,
    group, channel and topic owns a separate Muse thread. Label/type
    are display metadata only; the numeric id is the stable identity
    across renames.
    """
    msg = (update or {}).get("message") or (update or {}).get("edited_message") \
        or (update or {}).get("channel_post") or {}
    chat = msg.get("chat", {}) if isinstance(msg, dict) else {}
    chat_id = chat.get("id")
    topic = msg.get("message_thread_id") if isinstance(msg, dict) else None
    # General topic (1) is the group itself, not a separate chat.
    if topic == 1:
        topic = None
    key = str(chat_id) if topic is None else "%s:%s" % (chat_id, topic)
    label = chat.get("title") or chat.get("first_name") or chat.get("username") or ""
    return {"key": key, "chat_id": chat_id, "topic_id": topic,
            "type": chat.get("type", ""), "label": label}


def _chat_thread_entry(state, chat_id, meta=None):
    """Persistent routing table entry: Telegram chat -> Muse thread.

    Isolation contract (2026-12-21): an unmapped chat NEVER sends to
    whatever thread the browser has open (that is how a Telegram DM
    landed in main chat). New and migrated-unmapped entries force
    new_thread=True for the first turn; the captured threadUrl then
    becomes the chat's dedicated thread for every later turn.
    """
    threads = state.get("chat_threads")
    if not isinstance(threads, dict):
        threads = state["chat_threads"] = {}
    key = (meta or {}).get("key") or str(chat_id)
    entry = threads.get(key)
    if not isinstance(entry, dict):
        entry = {"new_thread": True, "chat": None, "archived": False,
                 "created_at": int(time.time())}
        threads[key] = entry
    if meta:
        if meta.get("label"):
            entry["label"] = meta["label"]  # rename updates label, id stable
        if meta.get("type"):
            entry["type"] = meta["type"]
        entry["chat_id"] = meta.get("chat_id", chat_id)
        entry["topic_id"] = meta.get("topic_id")
        entry["archived"] = False
    # Migration: legacy entries with no thread and no new_thread flag
    # were the ambient/main-chat bug. Force a dedicated thread.
    if not entry.get("chat") and not entry.get("new_thread"):
        entry["new_thread"] = True
    # Migration: a stored chat that is not a real /thread/<uuid> is not
    # a mapping — /thread/new placeholders (persisted at send time
    # before the landed UUID was captured) and /open titles both land
    # here. Treat as unmapped: provision once on the next turn and
    # capture the real id, instead of targeting the placeholder (or a
    # stale title) forever.
    if entry.get("chat") and not _real_thread_url(entry["chat"]):
        entry["chat"] = None
        entry["new_thread"] = True
    elif entry.get("chat"):
        entry["chat"] = _real_thread_url(entry["chat"])
    return entry


def _route_for_thread_url(state, thread_url):
    """Reverse lookup: which Telegram chat owns this Muse thread?
    Returns (route_key, entry) or (None, None). Normalizes trailing /."""
    if not thread_url:
        return None, None
    want = _real_thread_url(thread_url)
    if not want:
        return None, None
    for key, entry in (state.get("chat_threads") or {}).items():
        if isinstance(entry, dict) and _real_thread_url(entry.get("chat")) == want:
            return key, entry
    return None, None

def text_digest(text):
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _normalized_text(text):
    """Formatting-insensitive form for relay dedup: the DOM delta text
    and the delivered Telegram bubble differ in markdown/whitespace,
    so exact-text digests missed and the relay re-sent the same reply
    minutes later. Strip markdown markers, collapse whitespace."""
    t = str(text or "")
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)  # links -> label
    t = re.sub(r"[*_`#>~]", "", t)
    t = re.sub(r"\s+", " ", t)
    return t.strip().lower()


def _relay_digests(text):
    """Raw + normalized digests; check/store both for compat."""
    raw = str(text or "").strip()
    return {text_digest(raw), text_digest(_normalized_text(raw))}


# Contiguous offset tracking (message-loss race fix, 2026-11-24): text turns
# run in a thread pool (max_workers=4) while commands/voice/media are handled
# synchronously in the main loop, so a later update can complete (and persist
# its offset) while an earlier text turn is still in flight. Persisting that
# later offset means a restart in the window loses the earlier turn's reply
# for good -- Telegram never re-delivers a consumed update. Instead, every
# completed update records its next_offset here, and the persisted
# state["offset"] only advances over the contiguous completed prefix, so it
# never jumps over an in-flight turn. On restart, uncompleted updates
# re-deliver (a command may re-run; losing a user's text reply is worse).
# The set only ever holds out-of-order completions (bounded by the number of
# concurrent turns); entries at or below the persisted offset are pruned.
_OFFSET_DONE = set()


def _mark_offsets_done(state, next_offsets):
    """Record completed update(s) and advance the persisted offset over the
    contiguous completed prefix. next_offsets is one next_offset int, or an
    iterable of them (a text-turn batch covers a range). Returns the new
    persisted offset. Never moves the offset backwards."""
    with _STATE_LOCK:
        if isinstance(next_offsets, int):
            next_offsets = [next_offsets]
        for o in next_offsets:
            _OFFSET_DONE.add(int(o))
        offset = int(state.get("offset", 0) or 0)
        _OFFSET_DONE.difference_update({o for o in _OFFSET_DONE if o <= offset})
        while (offset + 1) in _OFFSET_DONE:
            offset += 1
            _OFFSET_DONE.discard(offset)
        if offset != int(state.get("offset", 0) or 0):
            state["offset"] = offset
            save_state(state)
        return offset


def _suppress_relay_replies(state, texts):
    with _STATE_LOCK:
        suppress = list(state.get("relay_suppress", []))
        joined = "\n\n".join(str(t or "") for t in texts)
        for text in list(texts) + [joined]:
            for digest in _relay_digests(text):
                if digest not in suppress:
                    suppress.append(digest)
        state["relay_suppress"] = suppress[-500:]
        save_state(state)


def suppress_relay_reply(state, text):
    _suppress_relay_replies(state, [text])


# Relay freshness bounds (stale-delta fix v2, 2026-11-17): v1 capped a
# batch at 3, but a batch has NO age check — the driver returns messages
# with no timestamps, digest dedup only catches already-forwarded ones,
# and the cap still delivered the newest 3 of any backlog. That is exactly
# what happened at 21:58:13 UTC: the bot's browser had been idle-down for
# ~1900s, the read returned a batch of 4, v1 dropped 1 and forwarded 3
# stale messages into the owner's DM. The DM mirrors the main chat, so a
# dropped message is still visible to the owner in the main chat, while a
# stale dump spams him — so v2 drops first and delivers at most one:
#   * untrusted read (failed reads since last success, OR no successful
#     relay read in the last 90s / never, OR the browser is idle-down):
#     a multi-message batch is backlog by definition — drop the WHOLE
#     batch, send nothing. A singleton is still delivered (bounded to 1,
#     and a long turn can legitimately make the next read a singleton
#     after a >90s gap).
#   * trusted read (recent successful read, no failures, browser up):
#     up to _RELAY_TRUSTED_CAP (5) messages per poll are delivered, in
#     order. Multi-bubble fix (2026-11-18): the v2 assumption that "a
#     fresh reply arrives as 1 message per poll" is FALSE — Muse can
#     answer in 2+ bubbles that land together as one fresh batch, and
#     capping that batch at 1 silently ate every bubble but the last.
#     The stale protection is the untrusted-drop above, not this cap:
#     backlog can only appear after a failure, a >90s gap, idle-down,
#     or a thread change, and every one of those makes the read
#     untrusted. A trusted batch of up to 5 is a fresh multi-bubble
#     reply; above 5 only the newest 5 are delivered, the rest dropped.
# Freshness proxy is the relay's own poll timing (relay_last_ok_at, the
# epoch of the last successful /muse/read, persisted in state.json) plus
# browser_state, because the driver gives no per-message timestamps.
_RELAY_MAX_GAP_S = 90             # max seconds since last successful relay read to trust a batch
_RELAY_TRUSTED_CAP = 5            # max messages delivered from one batch, even when trusted


def _relay_mark_forwarded(state, msgs):
    """Mark raw delta messages as already-forwarded (dropped, not sent)."""
    forwarded = state.get("relay_forwarded", [])
    forwarded_set = set(forwarded)
    for text in msgs or []:
        text = str(text or "").strip()
        if not text:
            continue
        for digest in _relay_digests(text):
            if digest not in forwarded_set:
                forwarded_set.add(digest)
                forwarded.append(digest)
    state["relay_forwarded"] = forwarded[-500:]


def _pending_turn_fresh(pending, thread_url, now, last_known_thread=None):
    """True when a pending long-turn marker may still own this read.

    D2 fix 2026-11-30: a missing thread_url (driver did not report one)
    must NOT by itself make the marker unfresh — previously pending_fresh
    required thread_url to be truthy and equal, so a reply on a thread
    the driver did not name was delivered to OWNER_ID instead of the
    originating chat. But an unknown thread must not override evidence
    of a switch either: when thread_url is None, fall back to the last
    known thread (state["relay_thread_url"]) — fresh only if that is
    unknown too or still matches the pending thread. Age (2h) bounds it.
    """
    thread = (pending or {}).get("thread_url")
    since = int((pending or {}).get("since") or 0)
    if not thread or since <= 0:
        return False
    if (now - since) >= _LONG_TURN_PENDING_MAX_AGE_S:
        return False
    if thread_url is None:
        return last_known_thread is None or last_known_thread == thread
    return thread_url == thread


def relay_muse_deltas(state):
    """Forward new assistant messages from the Muse main chat to the owner DM.

    Stale batches are dropped, not dumped. The driver's delta counter is
    per-thread and in-memory, so a thread switch, a cold browser restart
    after idle-down, or a read that follows timed-out reads can re-cover
    old messages: the digest dedup alone cannot catch them, because
    messages that arrived during a blackout were never marked forwarded,
    and a suppressed digest is consumed on first sight. So: a thread
    change drops the whole batch and re-baselines; an untrusted read
    (failed reads, a >90s gap since the last successful read, no prior
    successful read, or the browser idle-down) drops a multi-message
    batch whole and delivers at most a singleton; even a trusted read
    delivers up to _RELAY_TRUSTED_CAP (5) messages per poll, in order.
    Suppressed digests
    are promoted to forwarded so a re-appearing copy is still recognised
    as seen.

    v3: the relay never reads a cold browser (see the health gate below).
    A cold read both relaunches the browser and overwrites the driver's
    delta counter with the mid-render undercount, so old messages then
    re-surface one per poll as singletons — exactly the leak v2's
    multi-batch drop cannot catch (seen live: 22:13–23:18 UTC, one
    stale forward per poll while idle-down). Skipping the read while the
    browser is down closes that path at the source.
    """
    # v3 health gate: only read a browser that is already running. If it
    # is down, nothing can have produced a fresh message since it went
    # down, so a read could only return re-rendered old ones — and the
    # read itself would relaunch the browser, resetting the render and
    # churning close/relaunch every poll (the "Idle close" spam). Skip
    # the read entirely; the next poll retries once someone else drives
    # the browser up. Deliberately NOT the literal "drop idle_down
    # singletons" rule: daemon state goes idle-down 600s after the last
    # DM turn even while another agent is actively driving this bot's
    # browser, and dropping those fresh singletons would silence the
    # relay during live work (e.g. 21:26 forwards went out as
    # singletons while state was idle-down). The health check is the
    # live signal; the state flag is only a stale proxy.
    try:
        _h = muse_health(timeout=15)  # auth-failed /health re-probe exceeds 5s
        _browser_running = bool(_h.get("browserRunning"))
    except Exception:
        _browser_running = False
    if not _browser_running:
        return
    try:
        data = muse_get("/muse/read", timeout=30)
    except Exception as e:
        failures = int(state.get("relay_failures", 0)) + 1
        state["relay_failures"] = failures
        save_state(state)
        log.warning("Muse delta read failed: %s (consecutive failures: %d)", e, failures)
        return
    if not isinstance(data, dict):
        # Round 4: a non-dict payload used to crash the daemon on
        # data.get() below (the relay call was unguarded). Treat it
        # as a failed read instead.
        failures = int(state.get("relay_failures", 0)) + 1
        state["relay_failures"] = failures
        save_state(state)
        log.warning("Muse delta read returned non-dict payload (%r); skipping this poll (consecutive failures: %d)",
                    type(data), failures)
        return

    now = int(time.time())
    failures = int(state.get("relay_failures", 0))
    last_ok = int(state.get("relay_last_ok_at", 0) or 0)
    gap = (now - last_ok) if last_ok > 0 else None
    idle_down = state.get("browser_state") == "idle-down"
    untrusted = []
    if failures:
        untrusted.append("failures=%d" % failures)
    if gap is None:
        untrusted.append("no prior successful relay read")
    elif gap > _RELAY_MAX_GAP_S:
        untrusted.append("gap=%ds" % gap)
    if idle_down:
        untrusted.append("browser idle-down")
    thread_url = data.get("threadUrl") if isinstance(data, dict) else None
    last_thread_url = state.get("relay_thread_url")
    if thread_url:
        state["relay_thread_url"] = thread_url
    if thread_url and last_thread_url and thread_url != last_thread_url:
        # Delta window invalid: the driver's counter is per-thread, so
        # this batch may re-cover old messages from the other thread.
        # EXCEPT when a fresh pending long turn is waiting for its
        # reply on the thread we just switched TO: that batch is the
        # expected reply, not stale backlog, so fall through to the
        # pending-turn path below instead of dropping it. (Delivering
        # this batch to the pending origin here would be wrong: it is
        # the new thread's deltas, not the pending reply. The marker
        # is also deliberately NOT popped: it is spent only when its
        # reply is delivered below, or when it goes stale by age, so
        # a thread excursion cannot silently lose the reply.)
        _pt = state.get("relay_pending_turn") or {}
        _pt_fresh = _pending_turn_fresh(_pt, thread_url, now, last_thread_url)
        if not _pt_fresh:
            # A marker stale by age is dropped here too: this branch
            # returns before the stale-pop below, so without this a
            # dead marker would linger until a same-thread poll.
            _pt_stale = (
                not _pt.get("thread_url")
                or not int(_pt.get("since") or 0)
                or (now - int(_pt.get("since") or 0)) >= _LONG_TURN_PENDING_MAX_AGE_S
            )
            if _pt_stale:
                state.pop("relay_pending_turn", None)
            msgs = data.get("messages", []) or []
            _relay_mark_forwarded(state, msgs)
            state["relay_failures"] = 0
            state["relay_last_ok_at"] = now
            save_state(state)
            log.info("Muse delta relay: thread changed %s -> %s, dropped %d stale deltas",
                     last_thread_url, thread_url, len(msgs))
            return

    # Long-turn handoff (2026-11-20): the daemon itself sent a prompt and
    # is still waiting (or gave up waiting) for its reply. New deltas on
    # that thread are the expected reply, not a random backlog, so they
    # are delivered even when the read looks untrusted. A stale override
    # (>2h) is dropped.
    pending_turn = state.get("relay_pending_turn") or {}
    pending_thread = pending_turn.get("thread_url")
    pending_since = int(pending_turn.get("since") or 0)
    pending_fresh = _pending_turn_fresh(pending_turn, thread_url, now, last_thread_url)
    if pending_turn and not pending_fresh:
        # Only drop a marker that is stale by age (or malformed). A
        # mere thread mismatch must NOT drop it: the browser may have
        # switched away from the pending thread and back while the
        # long turn is still running, and dropping the marker here
        # would silently lose the reply. _LONG_TURN_PENDING_MAX_AGE_S
        # (2h) bounds how long a marker can live.
        _pending_stale = (
            not pending_thread
            or not pending_since
            or (now - pending_since) >= _LONG_TURN_PENDING_MAX_AGE_S
        )
        if _pending_stale:
            state.pop("relay_pending_turn", None)

    suppress = list(state.get("relay_suppress", []))
    consumed_suppress = set()
    forwarded = state.get("relay_forwarded", [])
    forwarded_set = set(forwarded)
    new_texts = []
    messages = data.get("messages", []) or []
    origins = data.get("origins", []) or []
    # Backward compat: a driver that does not report origins -> mirror
    # everything (the old behaviour).
    if len(origins) != len(messages):
        origins = ["shim"] * len(messages)
    for text, origin in zip(messages, origins):
        text = str(text or "").strip()
        if not text:
            continue
        digest = text_digest(text)
        digests = _relay_digests(text)
        if origin == "browser" and not pending_fresh:
            # Reply to a prompt the owner typed in the browser. They are
            # already looking at it - forwarding it to Telegram is just a
            # duplicate ding. Mark it seen so it never re-appears, send nothing.
            # (A pending turn overrides this: the daemon itself is waiting
            # for a reply on this thread, so the deltas are the expected
            # reply even if attribution called them browser-origin.)
            for _d in digests:
                if _d not in forwarded_set:
                    forwarded_set.add(_d)
                    forwarded.append(_d)
            log.info("Muse delta relay: skipped browser-origin delta (%d chars)", len(text))
            continue
        if digests & set(suppress):
            # Promote to forwarded: a suppressed reply that re-appears
            # in a later delta window must still be recognised as seen.
            consumed_suppress.update(digests & set(suppress))
            for _d in digests:
                if _d not in forwarded_set:
                    forwarded_set.add(_d)
                    forwarded.append(_d)
            continue
        if digests & forwarded_set:
            continue
        new_texts.append((digest, text))

    if pending_fresh and new_texts:
        log.info("Muse delta relay: delivering %d deltas for pending turn "
                 "despite untrusted (%s)", len(new_texts), ", ".join(untrusted))
    if untrusted and new_texts and not pending_fresh:
        # Backlog by definition: never deliver any of it, singleton
        # included. After a cold baseline-EMPTY start the transcript
        # renders gradually, so old messages re-surface one per poll;
        # delivering that singleton is the duplicate-minutes-later
        # leak. A genuine long-turn reply is covered by pending_fresh;
        # anything else dropped here remains visible in the Muse app.
        for digest, _text in new_texts:
            for _d in _relay_digests(_text):
                if _d not in forwarded_set:
                    forwarded_set.add(_d)
                    forwarded.append(_d)
        log.info("Muse delta relay: dropped whole batch of %d stale deltas "
                 "(untrusted: %s)", len(new_texts), ", ".join(untrusted))
        new_texts = []
    elif len(new_texts) > _RELAY_TRUSTED_CAP:
        # Even a trusted read never dumps a batch: deliver only the
        # first messages, in order, drop the rest. Round 4: the old
        # code delivered the NEWEST 5, so a fresh multi-bubble reply
        # over 5 bubbles lost its opening bubbles. A trusted batch is
        # fresh by the relay's own gate (recent successful read, no
        # failures), so oldest-first preserves the reply.
        dropped = new_texts[_RELAY_TRUSTED_CAP:]
        for digest, _text in dropped:
            forwarded_set.add(digest)
            forwarded.append(digest)
        log.info("Muse delta relay: dropped %d stale deltas, delivering "
                 "first %d (batch %d, trusted)",
                 len(dropped), _RELAY_TRUSTED_CAP, len(new_texts))
        new_texts = new_texts[:_RELAY_TRUSTED_CAP]

    dest = None
    if pending_fresh and pending_turn.get("chat_id") is not None:
        dest = pending_turn["chat_id"]
    else:
        _rk, _re = _route_for_thread_url(state, thread_url)
        if _re is not None and _re.get("chat_id") is not None:
            dest = _re["chat_id"]
        elif os.environ.get("TG_RELAY_MAIN_TO_DM", "").strip().lower() in ("1", "true", "yes", "on"):
            dest = OWNER_ID
    if dest is None and new_texts:
        # Isolation: deltas from main/unmapped thread never mirror into
        # a Telegram chat. Mark seen so they cannot resurface later.
        for digest, _text in new_texts:
            for _d in _relay_digests(_text):
                if _d not in forwarded_set:
                    forwarded_set.add(_d)
                    forwarded.append(_d)
        log.info("isolation: dropped %d delta(s) from unmapped thread %s",
                 len(new_texts), thread_url)
        new_texts = []
    _streamed = []
    if pending_fresh:
        _streamed = [m for m in (pending_turn.get("streamed") or [])
                     if isinstance(m, dict) and m.get("message_id")
                     and not m.get("final")]
        _streamed.sort(key=lambda m: m.get("bubble_index", 0))
    for _si, (digest, text) in enumerate(new_texts):
        try:
            if _si < len(_streamed):
                # Round 8: late relay delivery edits the streamed
                # partial in place; never a second copy.
                try:
                    tg_call("editMessageText",
                            {"chat_id": dest,
                             "message_id": _streamed[_si]["message_id"],
                             "text": text[:4000]}, timeout=30)
                    ok = True
                except Exception as e:
                    ok = "not modified" in str(e).lower()
                    if not ok:
                        log.warning("stream relay edit failed: %s", e)
            else:
                ok = send_reply(dest, text)
            if not ok:
                log.warning("Muse delta relay to %s failed: digest=%s len=%d", dest, digest, len(text))
                continue
            log.info("Muse delta relay: forwarded to %s (%d chars)", dest, len(text))
            forwarded_set.add(digest)
            forwarded.append(digest)
        except Exception as e:
            log.warning("Muse delta relay to %s failed: digest=%s len=%d error=%s", dest, digest, len(text), e)
            continue

    if pending_fresh and new_texts:
        # Spend the pending-turn override only when every digest was delivered.
        if all(digest in forwarded_set for digest, _ in new_texts):
            state.pop("relay_pending_turn", None)

    with _STATE_LOCK:
        current = list(state.get("relay_suppress", []))
        state["relay_suppress"] = [d for d in current if d not in consumed_suppress]
    state["relay_forwarded"] = forwarded[-500:]
    state["relay_failures"] = 0
    state["relay_last_ok_at"] = now
    save_state(state)


def _daemon_bot_name():
    """Bot name for the health-watch service field. Prefer the bot directory
    from STATE_FILE (<install-dir>/bots/<bot>/state.json); fall back to the
    working directory. getcwd() alone is wrong when the daemon is started
    manually from another directory."""
    override = os.environ.get("SERVICE_NAME")
    if override:
        return override.replace("telegram-daemon@", "").replace(".service", "")
    try:
        parent = os.path.basename(os.path.dirname(os.path.abspath(STATE_FILE)))
        if parent and parent not in (".", ""):
            return parent
    except Exception:
        pass
    return os.path.basename(os.getcwd())


def write_status(state):
    """Write the status consumed by the health-watch script."""
    try:
        try:
            h = muse_health(timeout=15)
            shim = {k: bool(h.get(k)) for k in
                    ("browserRunning", "loggedIn", "composerReady")}
            shim["authState"] = h.get("authState")
        except Exception:
            shim = {"browserRunning": False, "loggedIn": False,
                    "composerReady": False, "error": "health failed"}
        # D5 (2026-11-30): muse_ok must never claim the turn path works
        # when the shim itself is down. Shim server unreachable, or a
        # browser that is UP but logged out, means turns cannot succeed.
        # A browser that is merely idle-down is fine — it cold-starts on
        # the next turn — so that alone does not fail muse_ok.
        # Composer checked too: browser up + logged in + composer never
        # renders is a wedged tab, not healthy. Idle-down stays fine.
        shim_ok = ("error" not in shim) and (
            not shim["browserRunning"]
            or (shim["loggedIn"] and shim["composerReady"]))
        muse_ok = bool(_MUSE_STATUS["ok"] and shim_ok)
        status = {
            "bot": BOT_USERNAME,
            "service": "telegram-daemon@%s.service" % _daemon_bot_name(),
            "ts": int(time.time()),
            "pid": os.getpid(),
            "last_poll_at": _POLL_STATUS["at"],
            "last_poll_ok": _POLL_STATUS["ok"],
            "pending_updates": _POLL_STATUS["pending"],
            "in_turn": _TURN_STATUS["in_turn"],
            "turn_started_at": _TURN_STATUS["started_at"],
            "muse_ok": muse_ok,
            "shim_ok": shim_ok,
            "last_muse_error": _MUSE_STATUS["error"],
            "last_muse_error_at": _MUSE_STATUS["error_at"],
            "last_muse_success_at": _MUSE_STATUS["success_at"],
            "browser_state": state.get("browser_state", "up"),
            "poll_interval_s": POLL_TIMEOUT,
            "shim": shim,
        }
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(status, f)
        os.replace(tmp, STATUS_FILE)
    except Exception as e:
        log.warning("write_status failed: %s", e)


def send_reply(chat_id, text, reply_markup=None, notify=True,
               reply_to_message_id=None):
    """Send a (possibly long) reply, chunked at 4000 chars.
    Returns True only if every chunk was sent. Callers that need to know
    whether the user actually got the reply must check this -- a failed
    send used to be silently swallowed here."""
    for i in range(0, len(text), 4000):
        chunk = text[i : i + 4000]
        # One loud ping per turn: only the first chunk may notify;
        # continuation chunks are silent so a long reply cannot train
        # the owner to mute the bot. Reply-to on the first chunk also
        # breaks through muted-group smart notifications.
        payload = {"chat_id": chat_id, "text": chunk,
                   "disable_notification": not (notify and i == 0)}
        if i == 0 and reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if i == 0 and reply_to_message_id is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True}
        try:
            tg_call("sendMessage", payload, timeout=30)
        except Exception as e:
            log.error("sendMessage failed: %s", e)
            return False
    return True


def approval_keyboard():
    return {"inline_keyboard": [[{"text": "Approve once", "callback_data": "appr:approve"}, {"text": "Always approve", "callback_data": "appr:always"}, {"text": "Deny", "callback_data": "appr:deny"}]]}


_RELAY_LOCK = threading.Lock()


def _relay_deltas_async(state):
    """Run relay_muse_deltas in a background thread, one at a time.

    If a relay is already running, skip this cycle: the next poll
    batch re-triggers it, and deltas are cursor-based so nothing is
    lost by coalescing.
    """
    if not _RELAY_LOCK.acquire(blocking=False):
        return
    def _run():
        try:
            relay_muse_deltas(state)
        except Exception as e:
            log.error("Muse delta relay failed (polling continues): %s",
                      e, exc_info=True)
        finally:
            _RELAY_LOCK.release()
    threading.Thread(target=_run, name="delta-relay", daemon=True).start()


def react_to_inbound_async(chat_id, message_id):
    """Inbound reaction off the ack path (one HTTP round trip)."""
    threading.Thread(
        target=react_to_inbound, args=(chat_id, message_id),
        name="inbound-reaction", daemon=True).start()


def react_to_inbound(chat_id, message_id):
    """Acknowledge an allowed inbound message without involving Muse."""
    if message_id is None:
        return
    try:
        tg_call(
            "setMessageReaction",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reaction": [{"type": "emoji", "emoji": INBOUND_REACTION}],
            },
            timeout=30,
        )
    except Exception as e:
        log.error("setMessageReaction failed for message %s: %s", message_id, e)


def send_muse_reply(chat_id, reply, message_id=None):
    """Send Muse's reply; the inbound reaction is handled before the turn."""
    send_reply(chat_id, reply, reply_to_message_id=message_id)
    return reply


def send_muse_bubbles(chat_id, bubbles, message_id=None, sent_at_out=None):
    """Send every reply bubble as its own Telegram message, in order.

    Returns the list of texts actually delivered. Empty/whitespace-only
    bubbles are dropped before sending, so the returned list may be shorter
    than the input list. If sent_at_out is a list, the epoch when each
    delivered bubble was accepted by Telegram is appended to it, so
    sent_at_out[0] is the first user-visible reply time.
    """
    texts = [str(b or "").strip() for b in (bubbles or []) if str(b or "").strip()]
    sent = []
    sent_indexes = set()
    for i, text in enumerate(texts):
        if send_reply(chat_id, text, notify=(i == 0),
                      reply_to_message_id=message_id if i == 0 else None):
            sent.append(text)
            sent_indexes.add(i)
            if sent_at_out is not None:
                sent_at_out.append(time.time())
    if len(sent) != len(texts):
        lost = [i for i in range(len(texts)) if i not in sent_indexes]
        log.warning("chat %s: sent %d of %d bubbles; lost indexes %s", chat_id, len(sent), len(texts), lost)
    # No in-turn recovery: retrying would duplicate bubbles already sent.
    return sent


def _curl_telegram(url, form_args):
    """POST a multipart form to a Telegram Bot API URL with curl.

    SECURITY (fullpass 2026-11-30, F6): the URL carries the bot token,
    so it must never appear in the process argv — argv is visible in
    /proc/<pid>/cmdline to any local user while curl runs. The URL goes
    in a 0600 curl -K config file that is deleted right after; only the
    -F fields stay on argv (chat id, file paths, captions — no secrets).
    Returns the CompletedProcess, exactly like the old direct curl calls.
    """
    fd, cfg = tempfile.mkstemp(prefix="tgcurl-", suffix=".txt")
    try:
        os.chmod(cfg, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write('url = "%s"\n' % url.replace("\\", "\\\\").replace('"', '\\"'))
        return subprocess.run(
            ["curl", "-s", "-S", "--max-time", "120", "-K", cfg] + list(form_args),
            capture_output=True, text=True, timeout=150,
        )
    finally:
        try:
            os.remove(cfg)
        except OSError:
            pass


def send_voice(chat_id, ogg_path, notify=True):
    """Send an OGG Opus file as a Telegram voice message (sendVoice)."""
    result = _curl_telegram(
        f"{TG_API}/sendVoice",
        [
            "-F", f"chat_id={chat_id}",
            "-F", f"voice=@{ogg_path};type=audio/ogg",
            "-F", "disable_notification=%s" % ("false" if notify else "true"),
        ],
    )
    if result.returncode != 0:
        raise RuntimeError(f"curl sendVoice failed rc={result.returncode}: {result.stderr[:300]}")
    try:
        d = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"sendVoice bad response: {result.stdout[:300]}")
    if not d.get("ok"):
        raise RuntimeError(f"sendVoice Telegram error: {d}")
    return d


def send_photo(chat_id, photo_path, caption=None, notify=True):
    """Send a local image file as a Telegram photo (sendPhoto)."""
    form_args = [
        "-F", f"chat_id={chat_id}",
        "-F", f"photo=@{photo_path}",
        "-F", "disable_notification=%s" % ("false" if notify else "true"),
    ]
    if caption:
        form_args += ["-F", f"caption={caption}"]
    result = _curl_telegram(f"{TG_API}/sendPhoto", form_args)
    if result.returncode != 0:
        raise RuntimeError(f"curl sendPhoto failed rc={result.returncode}: {result.stderr[:300]}")
    try:
        d = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"sendPhoto bad response: {result.stdout[:300]}")
    if not d.get("ok"):
        raise RuntimeError(f"sendPhoto Telegram error: {d}")
    return d


# Telegram sendDocument caps at 50 MB (telegram-sender MAX_DOCUMENT_BYTES).
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024

# Extensions for files Muse may attach. Images go out as Telegram photos
# (sendPhoto, inline); everything else goes out as a document.
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def send_document(chat_id, file_path, filename=None, caption=None, notify=True):
    """Send a local file as a Telegram document (sendDocument).

    filename is the name Telegram shows; it defaults to the file's
    basename. Pass the real filename (with its real extension) so the
    document does not arrive as an anonymous .bin. Raises RuntimeError
    on failure, mirroring send_photo/send_voice. Files over the 50 MB
    Telegram cap raise instead of sending.
    """
    try:
        size = os.path.getsize(file_path)
    except OSError as e:
        raise RuntimeError(f"cannot read document file: {e}")
    if size > MAX_DOCUMENT_BYTES:
        raise RuntimeError(f"document is {size} bytes, over the 50 MB Telegram cap")
    name = filename or os.path.basename(file_path) or "file"
    # Keep the filename safe for curl's multipart filename= parameter
    # (a quote, semicolon, backslash or newline would break the field).
    name = re.sub(r'[";\\\r\n]', "_", name)
    form_args = [
        "-F", f"chat_id={chat_id}",
        "-F", f"document=@{file_path};filename={name}",
        "-F", "disable_notification=%s" % ("false" if notify else "true"),
    ]
    if caption:
        form_args += ["-F", f"caption={caption}"]
    result = _curl_telegram(f"{TG_API}/sendDocument", form_args)
    if result.returncode != 0:
        raise RuntimeError(f"curl sendDocument failed rc={result.returncode}: {result.stderr[:300]}")
    try:
        d = json.loads(result.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"sendDocument bad response: {result.stdout[:300]}")
    if not d.get("ok"):
        raise RuntimeError(f"sendDocument Telegram error: {d}")
    return d


def _mime_ext(mime):
    """Map a MIME type to a file extension (for fixing .bin names)."""
    m = (mime or "").lower()
    mapping = {
        "application/pdf": ".pdf",
        "text/plain": ".txt",
        "text/markdown": ".md",
        "text/csv": ".csv",
        "application/json": ".json",
        "text/xml": ".xml",
        "application/xml": ".xml",
        "text/html": ".html",
        "application/msword": ".doc",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.ms-excel": ".xls",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "application/vnd.ms-powerpoint": ".ppt",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
        "application/zip": ".zip",
    }
    if m in mapping:
        return mapping[m]
    if m.startswith("text/"):
        return ".txt"
    return ""


def _real_filename(downloaded_path, mime=""):
    """Return the real filename for a file the shim downloaded.

    The driver's _downloadMedia saves files as <timestamp>-<rand>-<name>;
    strip that prefix so Telegram shows the real name. If the name ends
    in .bin (the driver could not tell the type), fix the extension
    from the MIME type.
    """
    base = os.path.basename(downloaded_path) or "file"
    m = re.match(r"^[a-z0-9]+-[a-z0-9]{4}-(.+)$", base)
    if m:
        base = m.group(1)
    if base.endswith(".bin"):
        ext = _mime_ext(mime)
        if ext:
            base = base[:-4] + ext
    return base or "file"


def _is_static_asset_url(url):
    """True if a media URL is a UI/static asset, not a real file.

    Muse file cards show a file-type icon served from Next.js static
    assets (/_next/static/...). Those are not files the user wants;
    only the actual file is. Filter them out so an icon is never sent
    as a document or photo.
    """
    return "/_next/static/" in (url or "").lower()


def _media_urls(chat_target=None):
    """List media URLs currently in the Muse chat (no download).

    Returns a set of URLs, or None if the check failed (so the caller
    can skip the media pickup for this turn rather than risk resending
    old files). Best-effort; never raises.
    """
    try:
        path = "/muse/media"
        if chat_target:
            path += "?target=" + urllib.parse.quote(str(chat_target))
        data = muse_get(path, timeout=60)
        urls = data.get("urls", []) if isinstance(data, dict) else []
        return {u for u in urls if isinstance(u, str)}
    except Exception as e:
        log.warning("media list failed (skipping media pickup): %s", e)
        return None


_MEDIA_NO_TARGET = object()  # sentinel: caller did not pass a chat_target



def _media_identity(url):
    """Stable dedup identity: scheme/host/path, query+fragment stripped
    (signed URLs rotate params for the same asset)."""
    try:
        u = urllib.parse.urlparse(str(url))
        if u.scheme in ("http", "https"):
            return "%s://%s%s" % (u.scheme.lower(), u.netloc.lower(), u.path)
    except Exception:
        pass
    return str(url)


def _sandbox_refs(text):
    return re.findall(r"sandbox://[^\s)\]]+", text or "")


def maybe_send_new_media(chat_id, state, chat_target=_MEDIA_NO_TARGET, origin="telegram", reply_text=""):
    """Send any files Muse attached in the latest reply as Telegram documents.

    Compares the chat's current media URLs against state["sent_media_urls"]
    (None on first use: seeded with the chat's current URLs, so old files
    are never sent as if they were new). Any URL not seen before — and not
    a UI/static asset — is downloaded via the shim and sent (documents via
    sendDocument, images via sendPhoto), then recorded as sent. All
    downloaded files are deleted afterwards. Never raises; a failure is
    logged and, if a file could not be sent, noted to the user in text so
    it is not silently lost.

    chat_target is the Muse thread the turn was sent to, captured by the
    caller at submit time. None means the turn used no explicit target
    (the ambient thread). Only when the caller omits it entirely does the
    that Telegram chat's own per-chat entry get used.
    """
    if not isinstance(state, dict):
        return
    if origin != "telegram":
        # Scope: app-origin conversation NEVER forwards to Telegram.
        return
    with _MEDIA_LOCK:
        try:
            if chat_target is _MEDIA_NO_TARGET:
                chat_target = _chat_thread_entry(state, chat_id).get("chat")
            # Per-chat/thread dedup (global set blocked cross-chat and
            # signed-URL rotation broke identity). Legacy global list
            # seeds this chat's set once.
            per_chat = state.get("sent_media_by_chat")
            if not isinstance(per_chat, dict):
                per_chat = {}
                state["sent_media_by_chat"] = per_chat
            key = "%s|%s" % (chat_id, chat_target or "")
            # Bounded poll: image cards mount lazily after reply text.
            after = None
            for _poll in range(4):
                after = _media_urls(chat_target)
                if after is None:
                    return
                sent = per_chat.get(key)
                if sent is None:
                    legacy = state.get("sent_media_urls")
                    if legacy:
                        per_chat[key] = sorted({_media_identity(u) for u in legacy})
                    elif _sandbox_refs(reply_text):
                        # Fresh attachment in this reply: do not seed it away.
                        per_chat[key] = []
                    else:
                        # First sight, no legacy: baseline existing media
                        # so old photos never resend as new.
                        per_chat[key] = sorted({_media_identity(u) for u in after})
                        save_state(state)
                        return
                    save_state(state)
                    sent = per_chat[key]
                sent_ids = set(sent) if isinstance(sent, list) else set()
                new_urls = {u for u in after
                            if _media_identity(u) not in sent_ids
                            and not _is_static_asset_url(u)}
                if new_urls or _poll == 3:
                    break
                time.sleep(1.5)
            if not new_urls:
                refs = _sandbox_refs(reply_text)
                if refs:
                    log.warning("media pickup: reply has sandbox refs %s but no DOM media found for chat %s", refs, chat_id)
                return
            try:
                path = "/muse/media?download=1"
                if chat_target:
                    path += "&target=" + urllib.parse.quote(str(chat_target))
                data = muse_get(path, timeout=180)
            except Exception as e:
                log.warning("media download check failed: %s", e)
                return
            if not isinstance(data, dict):
                return
            downloads = data.get("downloads") or {}
            saved = downloads.get("saved", []) if isinstance(downloads, dict) else []
            to_delete = []
            sent_this_call = set()
            try:
                for entry in saved:
                    if not isinstance(entry, dict):
                        continue
                    fpath = entry.get("file", "")
                    if fpath:
                        to_delete.append(fpath)
                    url = entry.get("url", "")
                    if url not in new_urls or not fpath or entry.get("error"):
                        continue
                    if url in sent_this_call:
                        continue
                    if not os.path.exists(fpath):
                        continue
                    sent_this_call.add(url)
                    mime = entry.get("mime", "")
                    name = _real_filename(fpath, mime)
                    ext = os.path.splitext(name)[1].lower()
                    try:
                        if mime.startswith("image/") or ext in _IMAGE_EXTS:
                            send_photo(chat_id, fpath, notify=False)
                            log.info("Sent new image from Muse as photo: %s", name)
                        else:
                            send_document(chat_id, fpath, filename=name, notify=False)
                            log.info("Sent new file from Muse as document: %s (%d bytes)", name, entry.get("bytes", 0))
                    except Exception as e:
                        log.error("Could not send new file %s: %s", name, e)
                        try:
                            send_reply(chat_id, f"I made the file {name} but couldn't send it as a document: {e}")
                        except Exception:
                            pass
            finally:
                for p in to_delete:
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            # Record the new URLs as sent (cap the list so state stays small).
            sent_ids.update(_media_identity(u) for u in new_urls)
            per_chat[key] = sorted(sent_ids)[-200:]
            save_state(state)
        except Exception as e:
            log.warning("media pickup failed: %s", e)


def clean_for_speech(text):
    """Strip markdown/links/code/emoji so the text reads well out loud."""
    t = text or ""
    # Code blocks and inline code.
    t = re.sub(r"```.*?```", " ", t, flags=re.DOTALL)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    # Images and links: keep the visible text, drop the URL.
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    # Bare URLs.
    t = re.sub(r"https?://\S+", " ", t)
    # Headings, bold, italic, strikethrough, blockquotes, list markers.
    t = re.sub(r"^#{1,6}\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = re.sub(r"__([^_]+)__", r"\1", t)
    t = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"\1", t)
    t = re.sub(r"(?<!\w)_([^_]+)_(?!\w)", r"\1", t)
    t = re.sub(r"~~([^~]+)~~", r"\1", t)
    t = re.sub(r"^>\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.MULTILINE)
    t = re.sub(r"^\s*\d+\.\s+", "", t, flags=re.MULTILINE)
    # Emoji and other non-speech symbols.
    t = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\u2190-\u21FF\uFE0F]", " ", t)
    # Collapse whitespace.
    t = re.sub(r"\s+", " ", t).strip()
    # Truncate to a speakable length, cutting at a sentence boundary if possible.
    if len(t) > VOICE_MAX_CHARS:
        cut = t[:VOICE_MAX_CHARS]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
        if end > VOICE_MAX_CHARS // 2:
            t = cut[: end + 1]
        else:
            t = cut.rstrip() + "…"
    return t


def speak_text(text, voice_name):
    """Generate a voice clip for text with Muse's voice. Returns OGG path.

    Primary path: the fork's shim endpoint POST /v1/muse/speech (driver
    generateSpeech, same browser as chat). Fallback: the standalone
    speak.mjs helper (its own Chrome). Either way the MP3 is converted
    to OGG Opus with ffmpeg for Telegram sendVoice. Raises on failure.
    """
    clean = clean_for_speech(text)
    if not clean:
        raise RuntimeError("nothing speakable in the reply")
    mp3 = None
    mp3_from_script = False
    try:
        data = muse_post("/muse/speech", {"text": clean, "voice": voice_name}, timeout=SPEAK_TIMEOUT)
        mp3 = data.get("file")
        if not mp3 or not os.path.exists(mp3):
            raise RuntimeError(f"shim speech returned no usable file: {data}")
        log.info("Shim speech: %s (%d bytes)", mp3, data.get("bytes", 0))
    except Exception as e:
        log.warning("Shim speech failed (%s), falling back to speak.mjs", e)
        mp3 = _speak_via_script(clean, voice_name)
        mp3_from_script = True
    ogg = os.path.join(tempfile.gettempdir(), f"speak-{uuid.uuid4().hex}.ogg")
    try:
        conv = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", mp3,
             "-c:a", "libopus", "-b:a", "48k", ogg],
            capture_output=True, text=True, timeout=120,
        )
        if conv.returncode != 0 or not os.path.exists(ogg):
            raise RuntimeError(f"ffmpeg convert failed: {conv.stderr[-300:]}")
    finally:
        # Round 4: _speak_via_script mints a fresh mkdtemp dir per
        # fallback call and nothing ever deleted it (only the .ogg was
        # unlinked) — one leaked dir + mp3 per fallback voice reply.
        # The shim-speech mp3 is the shim's file; leave it alone.
        if mp3_from_script and mp3:
            shutil.rmtree(os.path.dirname(mp3), ignore_errors=True)
    return ogg


def _speak_via_script(clean, voice_name):
    """Fallback speech path: run speak.mjs (own Chrome) -> MP3. Returns the MP3 path."""
    tmpdir = tempfile.mkdtemp(prefix="speak-")
    mp3 = os.path.join(tmpdir, "clip.mp3")
    result = subprocess.run(
        ["node", SPEAK_SCRIPT, "--text", clean, "--voice", voice_name,
         "--out", mp3],
        capture_output=True, text=True, timeout=SPEAK_TIMEOUT,
    )
    if result.returncode != 0 or not os.path.exists(mp3):
        raise RuntimeError(
            f"speak.mjs failed rc={result.returncode}: "
            f"{(result.stdout + result.stderr)[-500:]}"
        )
    return mp3


def maybe_send_voice(chat_id, reply, state, voice_once=False):
    """If voice is on (or a one-shot was requested), speak the reply.

    Sends the voice message after the text reply. Never raises — on
    failure it logs and leaves the text reply as the answer.
    """
    if not (state.get("voice_on") or voice_once):
        return
    voice_name = state.get("voice_name", "Helio")
    log.info("Voice reply requested (voice=%s, once=%s)", voice_name, voice_once)
    ogg = None
    try:
        try:
            tg_call("sendChatAction", {"chat_id": chat_id, "action": "record_voice"}, timeout=15)
        except Exception:
            pass
        ogg = speak_text(reply, voice_name)
        send_voice(chat_id, ogg, notify=False)
        log.info("Voice message sent in chat %s (%s)", chat_id, voice_name)
    except Exception as e:
        log.error("Voice reply failed (text reply already sent): %s", e)
    finally:
        if ogg:
            try:
                os.unlink(ogg)
            except OSError:
                pass


# Web App approval button (2026-11-18): when a Muse approval is pending, the
# daemon ALSO DMs the owner a "Review approval" Web App button (Approve /
# Always approve / Deny) via send-tg-approve.sh, in addition to the text
# commands. The sender script always DMs the owner only,
# never the group. One button per distinct approval text; the dedupe hash
# is cleared whenever a decision is made, so a later approval with
# identical text still gets a fresh button. A sender failure never raises
# and never blocks the text note or the daemon loop.
# Set WEBAPP_APPROVE_SCRIPT to the sender script path; unset disables it.
_WEBAPP_APPROVE_SCRIPT = os.environ.get("WEBAPP_APPROVE_SCRIPT", "")
_webapp_approval_sent_hash = None
_webapp_approval_sent_at = 0.0
# Stale-button fix (2026-11-18): the shim approval has a short life the
# daemon cannot extend, and approval texts are generic ("A task needs
# review") so the same text recurs. Two holes made buttons go stale:
#  (1) the dedupe hash was only cleared by a text-command decide, so after
#      a Web App tap consumed the one-time token, later approvals with the
#      same text never got a fresh button;
#  (2) a button was sent from a single approval read and never re-verified,
#      so an approval that died between detection and tap left the owner with
#      a dead link.
# The dedupe is therefore time-bounded: a button for the same text is
# re-sent once it is older than _WEBAPP_APPROVAL_REFRESH_S while the
# approval is still pending, and the dedupe is cleared whenever no approval
# is pending (see check_approval_note). Approve tokens themselves never
# expire (one-time only), so a re-send is only needed when the old token
# was consumed; the refresh covers exactly that case.
_WEBAPP_APPROVAL_REFRESH_S = 120


# Bot identity for the approval button (2026-11-18 duplication fix): this
# file is shared by ALL bots' daemons, but send-tg-approve.sh defaults to
# the first configured bot when no bot is given. Every daemon was therefore
# sending buttons that created another bot's tokens and DM'd from the wrong
# bot, so a button triggered by one bot's approval decided another bot's
# shim instead — the owner would approve one bot's request and find the
# other's expired.
# Derive this daemon's own bot id from its shim port (the same mapping the
# sender script uses), falling back to the Telegram username.
# (_SHIM_PORT_TO_BOT / _USERNAME_TO_BOT are built from BOTS_JSON above.)


def _daemon_bot_id():
    """This daemon's bot id for the approval sender."""
    override = os.environ.get("BOT_SLUG")
    if override:
        return override
    try:
        import urllib.parse
        port = str(urllib.parse.urlparse(MUSE_SHIM_URL or "").port or "")
        if port in _SHIM_PORT_TO_BOT:
            return _SHIM_PORT_TO_BOT[port]
    except Exception:
        pass
    bot = _USERNAME_TO_BOT.get((BOT_USERNAME or "").lower())
    if bot:
        return bot
    return next(iter(BOTS))


def _webapp_button_text(text):
    """Approval text as shown on the Web App form, with a send-time note
    so the owner can tell at a glance whether the button is fresh. The
    dedupe hash is always computed from the raw text, never this."""
    sent = time.strftime("%H:%M:%S", time.gmtime())
    return (text or "") + "\n\nSent %s UTC - approvals expire fast, tap promptly." % sent


def send_webapp_approval_button(text):
    """Best-effort: DM the owner the Web App approval button for this pending
    approval text. Returns True if the sender reported ok. Never raises.
    One button per distinct approval text; a button older than
    _WEBAPP_APPROVAL_REFRESH_S is re-sent (fresh one-time token) while the
    approval is still pending."""
    if not _WEBAPP_APPROVE_SCRIPT:
        return False
    global _webapp_approval_sent_hash, _webapp_approval_sent_at
    try:
        import hashlib
        raw = text or ""
        bot = _daemon_bot_id()
        h = hashlib.sha256((bot + "\n" + raw).encode()).hexdigest()
        if h == _webapp_approval_sent_hash:
            if time.time() - _webapp_approval_sent_at < _WEBAPP_APPROVAL_REFRESH_S:
                return False
            log.info("Web App approval button stale (>%ss), re-sending fresh button", _WEBAPP_APPROVAL_REFRESH_S)
        result = subprocess.run(
            [_WEBAPP_APPROVE_SCRIPT, bot, _webapp_button_text(raw)],
            capture_output=True, text=True, timeout=60,
        )
        out = (result.stdout or "") + (result.stderr or "")
        if result.returncode == 0 and "ok: True" in out:
            _webapp_approval_sent_hash = h
            _webapp_approval_sent_at = time.time()
            log.info("Web App approval button sent to the owner (bot=%s)", bot)
            return True
        log.warning("Web App approval button send failed (rc=%s): %s", result.returncode, out[:300])
        return False
    except Exception as e:
        log.warning("Web App approval button send failed: %s", e)
        return False


def clear_webapp_approval_dedupe():
    """Clear the Web App approval dedupe so the next pending approval
    (even with identical text) gets a fresh button."""
    global _webapp_approval_sent_hash, _webapp_approval_sent_at
    _webapp_approval_sent_hash = None
    _webapp_approval_sent_at = 0.0
    # The details probe is keyed by approval text too: a decided
    # approval must never lend its probed content to the next one.
    _APPROVAL_DETAILS_CACHE.clear()


# Approval content (2026-12-01 cards fix — the owner: the Telegram message
# must say WHAT they are approving, not "a task needs your review"). The
# shim's /v1/muse/approval read already carries title/details for
# single-action cards; for grouped Review-only cards details is None
# until the approval-details probe (which CLICKS Review in the bot's
# browser) runs. That probe is cached per distinct approval text and
# runs at most once per TTL while the approval is pending, never on
# every note — and the cache is cleared with the dedupe above.
_APPROVAL_DETAILS_CACHE = {}
_APPROVAL_DETAILS_TTL_S = 120


def _is_review_summary_text(text):
    """True when the card text is only a grouped summary ("25 tasks
    need review" / "A task needs review") — no actionable content."""
    return bool(re.search(r"tasks?\s+needs?\s+review", text or "", re.IGNORECASE))


def _format_approval_note(bot_name, text, title, details):
    """Build the Telegram approval message: who is asking, WHAT is
    being asked (title), and the full Muse request text. Pure.
    When the probed details differ from the card text, title + details
    are shown (the title's first line is not repeated inside the
    body); otherwise the card text itself is the whole message — a
    single-action card already carries its full request. Capped at
    1900 chars; the Web App form and the Mini App carry the uncut text.
    """
    card = (text or "").strip()
    body = (details or "").strip()
    name = (bot_name or "Muse").strip() or "Muse"
    if body and body != card:
        head = (title or "").strip()
        if head and body.startswith(head):
            body = body[len(head):].lstrip("\n").strip()
        parts = [p for p in (head, body) if p]
        return ("%s is asking for approval:\n\n%s" % (name, "\n\n".join(parts)))[:1900]
    if card:
        return ("%s is asking for approval:\n\n%s" % (name, card))[:1900]
    return "%s is asking for approval." % name


def _approval_details_for(text):
    """Fetch the probed approval details for this approval text, once
    per TTL. Returns (title, details) or (None, None). Never raises."""
    now = time.time()
    hit = _APPROVAL_DETAILS_CACHE.get(text)
    if hit and now - hit[0] < _APPROVAL_DETAILS_TTL_S:
        return hit[1]
    result = (None, None)
    try:
        data = muse_get("/muse/approval-details", timeout=30)
        if isinstance(data, dict):
            details = data.get("details")
            title = data.get("title")
            if isinstance(details, str) and details.strip():
                result = (title if isinstance(title, str) else None, details.strip())
                _APPROVAL_DETAILS_CACHE[text] = (now, result)
    except Exception as e:
        log.warning("Approval details probe failed: %s", e)
    return result


def _approval_display(data):
    """Display text for a shim /v1/muse/approval payload: who is asking
    and WHAT is being asked, with the full request text. Probes the
    details endpoint (once per distinct approval text, cached) when
    the card is only a review summary. The caller appends the
    reply-command suffix for the text note; the Web App button uses
    this text as-is (the form has its own buttons)."""
    data = data or {}
    text = (data.get("approval") or "").strip()
    title = data.get("title")
    details = data.get("details")
    if (not isinstance(details, str) or not details.strip()) and _is_review_summary_text(text):
        ptitle, pdetails = _approval_details_for(text)
        if pdetails:
            title, details = ptitle, pdetails
    name = _BOT_DISPLAY_NAMES.get(_daemon_bot_id(), "Muse")
    return _format_approval_note(
        name, text,
        title if isinstance(title, str) else None,
        details if isinstance(details, str) else None,
    )


_APPROVAL_NOTE_DEDUPE = {}


def check_approval_note(chat_id):
    """Check whether Muse is waiting for an approval decision, and if so
    tell the user. Never raises — a failed check just means no note.
    Stale-button guard: the button is only sent after a fresh re-check
    confirms the approval is still pending, and the dedupe is cleared
    whenever no approval is pending so the next approval (even with
    identical generic text) gets a fresh button."""
    try:
        data = muse_get("/muse/approval", timeout=30)
    except Exception as e:
        log.warning("Approval check failed: %s", e)
        return
    text = (data or {}).get("approval")
    if not text:
        _APPROVAL_NOTE_DEDUPE.clear()
        # No approval pending: the previous one is gone (decided or
        # expired), so drop the dedupe. Otherwise the next approval with
        # the same generic text would never get a button.
        clear_webapp_approval_dedupe()
        return
    # Always-allow (2026-12-01): if the owner already said Always for this
    # approval type, auto-decide it instead of re-prompting them. The
    # probe is skipped entirely when nothing is stored for this bot, so
    # the common path is unchanged. The probed details text is passed
    # as extra labels: the button list alone may hide the permission
    # rows (2026-12-01), and the match is scoped on them too.
    try:
        bot = _daemon_bot_id()
        if shim_decide.has_always_records(bot):
            _ptitle, _pdetails = _approval_details_for(text)
            _extra = "\n".join(
                s for s in (_ptitle, _pdetails)
                if isinstance(s, str) and s.strip())
            decided, _ak, _ad, _ainfo = shim_decide.maybe_auto_approve(
                bot, text,
                lambda a, al: shim_decide.call_shim_decide(
                    MUSE_SHIM_URL + "/muse/decide", a, al, timeout=60),
                _extra)
            if decided:
                clear_webapp_approval_dedupe()
                log.info("Approval auto-approved (always-allow) bot=%s", bot)
                return
    except Exception as e:
        log.warning("Always-allow auto-approve check failed: %s", e)
    display = _approval_display(data)
    # Single-shot dedupe (round 9): mid-turn surfacing + turn-end check
    # + watchdog must not send the same approval note repeatedly.
    _dk = hashlib.sha256(display.encode()).hexdigest()
    if time.time() - _APPROVAL_NOTE_DEDUPE.get(_dk, 0) < 180:
        return
    _APPROVAL_NOTE_DEDUPE[_dk] = time.time()
    # One collapsed message: note + decide buttons + Mini App button.
    # (Was: note here, then a second Web App button DM to the owner —
    # two pings, and the button landed in DM even for a group origin.)
    _kb = approval_keyboard()["inline_keyboard"]
    _mini = miniapp_keyboard()
    if _mini:
        _kb = _kb + _mini["inline_keyboard"]
    _open = _open_in_claude_keyboard((data or {}).get("threadUrl"))
    if _open:
        _kb = _kb + _open["inline_keyboard"]
    send_reply(
        chat_id,
        display +
        "\n\nReply /approve to allow it, /always_allow to always allow it, or /deny to refuse.",
        reply_markup={"inline_keyboard": _kb},
    )
    # Re-verify immediately before sending the button: the approval may
    # have died between the read above and now, and a button for a dead
    # approval is exactly the stale link the owner hit. A failed re-check
    # skips the button (the text note above already went out) but never
    # breaks the loop.
    try:
        fresh = muse_get("/muse/approval", timeout=15)
    except Exception as e:
        log.warning("Approval re-check failed, skipping Web App button: %s", e)
        return
    fresh_text = (fresh or {}).get("approval")
    if not fresh_text:
        clear_webapp_approval_dedupe()
        log.info("Approval gone on re-check, Web App button skipped")
        return
    # Web App button already collapsed into the note above.


def handle_callback_query(data, chat_id, message_id, callback_id, from_id, state):
    if not data.startswith("appr:"):
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Unknown button."}, timeout=15)
        except Exception as e:
            log.warning("answerCallbackQuery failed: %s", e)
        return False

    suffix = data[len("appr:"):]
    cmd_map = {"approve": "approve", "always": "always-allow", "deny": "deny",
               # 2026-11-30 wording fix: same decision under any wording.
               "allow": "approve", "allow_once": "approve",
               "approve_once": "approve", "always_allow": "always-allow",
               "always_approve": "always-allow", "allow_always": "always-allow"}
    if suffix not in cmd_map:
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Unknown button."}, timeout=15)
        except Exception as e:
            log.warning("answerCallbackQuery failed: %s", e)
        return False

    cmd = cmd_map[suffix]

    if from_id != OWNER_ID:
        try:
            tg_call("answerCallbackQuery", {"callback_query_id": callback_id, "text": "Only the owner can approve or deny.", "show_alert": True}, timeout=15)
        except Exception as e:
            log.warning("answerCallbackQuery failed: %s", e)
        return False

    try:
        tg_call("answerCallbackQuery", {"callback_query_id": callback_id}, timeout=15)
    except Exception as e:
        log.warning("answerCallbackQuery failed: %s", e)

    if message_id is not None:
        try:
            tg_call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}}, timeout=15)
        except Exception as e:
            log.warning("editMessageReplyMarkup failed: %s", e)

    try:
        return handle_command(cmd, "", chat_id, state)
    except Exception as e:
        log.error("callback decide failed: %s", e)
        send_reply(chat_id, f"Sorry, the button hit an error: {e}")
        return False


# Approvals idempotency (2026-11-30): a double-tapped inline button, or
# /approve typed while a button tap is in flight, used to fire two
# /muse/decide calls at the shim with no daemon-side guard. Serialize
# decides and suppress a repeat of the same decision within 30s of a
# success (a genuinely new approval that fast is surfaced again by
# check_approval_note and the user re-taps). Failures are never deduped:
# a failed decide must always be retryable.
# Dedupe key (2026-12-01): (cmd, approval signature), not cmd alone —
# the old cmd-only key swallowed a repeat Always tap for a NEW approval
# within 30s of the last one ("Already decided that one just now") even
# though it was a different approval. A new approval (different
# signature) is never deduped; only the same decision for the same
# approval collapses.
_DECIDE_LOCK = threading.Lock()
_LAST_DECIDE_OK = {"cmd": None, "sig": None, "at": 0.0}
_DECIDE_DEDUPE_S = 30


# Command aliases (2026-11-30 wording fix): /allow, /always,
# /approve-once, /decline, ... all mean the same as /approve /
# /always-allow / /deny. The canonical form is what gets deduped and
# logged, so a tap and a typed command for the same decision collapse.
_APPROVAL_CMD_ALIASES = {
    "approve": "approve", "allow": "approve",
    "approve-once": "approve", "allow-once": "approve",
    "approve_once": "approve", "allow_once": "approve",
    "always-allow": "always-allow", "always": "always-allow",
    "always-approve": "always-allow", "always_allow": "always-allow",
    "always_approve": "always-allow", "allow-always": "always-allow",
    "allow_always": "always-allow",
    "deny": "deny", "decline": "deny", "reject": "deny",
}


def handle_command(cmd, arg, chat_id, state):
    """Handle a /command. Returns True if it was a command (handled)."""
    if cmd == "new":
        entry = _chat_thread_entry(state, chat_id)
        entry["new_thread"] = True
        entry["chat"] = None
        save_state(state)
        send_reply(chat_id, "Fresh Muse chat started. Send your next message and it'll go to a new thread.")
        return True
    if cmd == "help":
        send_reply(chat_id, HELP_TEXT)
        return True
    if cmd in ("stop", "cancel"):
        try:
            r = muse_post("/muse/stop", {}, timeout=30)
            if r.get("stopped"):
                send_reply(chat_id, "Stopped the running turn.")
            else:
                send_reply(chat_id, "No turn is running right now.")
        except Exception as e:
            send_reply(chat_id, f"Stop failed: {e}")
        return True

    if cmd in ("app", "start"):
        keyboard = miniapp_keyboard(_chat_thread_entry(state, chat_id).get("chat"))
        if keyboard is None:
            send_reply(chat_id, "The Mini App isn't configured for this bot yet.")
        else:
            send_reply(chat_id,
                       "Open the chat app — your threads, streaming replies, and file uploads, in Telegram.",
                       reply_markup=keyboard)
        return True
    if cmd == "status":
        try:
            h = muse_health(timeout=15)
            text = (
                f"Muse: logged in={h.get('loggedIn')} browser={h.get('browserRunning')} "
                f"headless={h.get('headless')} viewer={h.get('viewerId')}"
            )
            if state.get("browser_state") == "idle-down" and not h.get("browserRunning"):
                text += (
                    f"\nBrowser is down (idle — closed after {MUSE_IDLE_TIMEOUT // 60} min "
                    f"with no messages to save RAM). It restarts on your next message."
                )
            elif MUSE_IDLE_TIMEOUT > 0:
                text += f"\nBrowser closes after {MUSE_IDLE_TIMEOUT // 60} min idle to save RAM."
            send_reply(chat_id, text)
        except Exception as e:
            send_reply(chat_id, f"Muse health check failed: {e}")
        return True
    if cmd == "chats":
        page = 1
        if arg:
            if not arg.strip().isdigit():
                send_reply(chat_id, "Usage: /chats [page] — page must be a number.")
                return True
            page = int(arg.strip())
            if page < 1:
                page = 1
        try:
            data = muse_get(f"/muse/chats?limit=10&offset={(page - 1) * 10}", timeout=60)
            note_browser_up(state)
            items = data if isinstance(data, list) else data.get("chats", data)
            if not isinstance(items, list):
                items = []
            total = data.get("total") if isinstance(data, dict) else None
            if not isinstance(total, int):
                total = len(items)
            if not items:
                if total == 0:
                    send_reply(chat_id, "No Muse chats found.")
                else:
                    send_reply(chat_id, f"No chats on page {page} ({total} total).")
                return True
            start = (page - 1) * 10
            lines = []
            for i, c in enumerate(items[:10]):
                title = c.get("title") or c.get("name") or str(c.get("id", "?"))
                lines.append(f"{start + i}. {title}")
            text = f"Recent Muse chats (page {page}):\n" + "\n".join(lines)
            if start + len(items[:10]) < total:
                text += f"\n\nMore chats — /chats {page + 1} for the next page."
            text += "\n\nUse /open <name or number> to switch to one."
            send_reply(chat_id, text)
        except Exception as e:
            send_reply(chat_id, f"Couldn't list chats: {e}")
        return True
    if cmd == "open":
        if not arg:
            send_reply(chat_id, "Usage: /open <chat name or number> — see /chats for the list.")
            return True
        parts = arg.split()
        page = 1
        if len(parts) > 1 and parts[-1].isdigit():
            page = int(parts[-1])
            target = " ".join(parts[:-1])
        else:
            target = arg
        if page < 1:
            page = 1
        try:
            data = muse_get(
                f"/muse/chat?target={urllib.parse.quote(target)}&max=8&offset={(page - 1) * 8}",
                timeout=90,
            )
            note_browser_up(state)
            msgs = data if isinstance(data, list) else data.get("messages", [])
            if not msgs:
                if page > 1:
                    send_reply(chat_id, f"Opened '{target}' — no messages on page {page}.")
                else:
                    send_reply(chat_id, f"Opened '{target}' but it has no messages to show.")
                return True
            lines = []
            for m in msgs[-8:]:
                role = m.get("role", "?")
                content = (m.get("content") or m.get("text") or "")[:400]
                lines.append(f"[{role}] {content}")
            if page > 1:
                header = f"Opened '{target}' (page {page}). Older messages:"
            else:
                header = f"Opened '{target}'. Recent messages:"
            send_reply(chat_id, header + "\n\n" + "\n\n".join(lines))
            if page == 1:
                # Persist only the landed real thread URL, never the
                # typed name/index (a non-UUID "chat" is not a mapping
                # and _chat_thread_entry migrates it back to unmapped).
                _landed = None
                if isinstance(data, dict):
                    _landed = (_real_thread_url(data.get("landedUrl"))
                               or _real_thread_url(data.get("threadUrl")))
                if _landed:
                    _e = _chat_thread_entry(state, chat_id)
                    _e["chat"] = _landed
                    _e["new_thread"] = False
                    save_state(state)
        except Exception as e:
            send_reply(chat_id, f"Couldn't open '{arg}': {e}")
        return True
    if cmd == "read":
        page = 1
        if arg:
            if not arg.strip().isdigit():
                send_reply(chat_id, "Usage: /read [page] — page must be a number.")
                return True
            page = int(arg.strip())
            if page < 1:
                page = 1
        try:
            data = muse_get(f"/muse/chat?max=8&offset={(page - 1) * 8}", timeout=90)
            note_browser_up(state)
            msgs = data if isinstance(data, list) else data.get("messages", [])
            if not msgs:
                if page > 1:
                    send_reply(chat_id, f"No messages on page {page}.")
                else:
                    send_reply(chat_id, "The current Muse chat has no messages to show.")
                return True
            lines = []
            for m in msgs[-8:]:
                role = m.get("role", "?")
                content = (m.get("content") or m.get("text") or "")[:400]
                lines.append(f"[{role}] {content}")
            if page > 1:
                header = f"Current Muse chat (page {page}). Older messages:"
            else:
                header = "Current Muse chat:"
            send_reply(chat_id, header + "\n\n" + "\n\n".join(lines))
        except Exception as e:
            send_reply(chat_id, f"Couldn't read the chat: {e}")
        return True
    if cmd == "voice":
        a = (arg or "").strip()
        if a.lower() == "off":
            state["voice_on"] = False
            save_state(state)
            send_reply(chat_id, "Voice replies off. I'll answer in text only.")
            return True
        if a.lower() == "on":
            state["voice_on"] = True
            save_state(state)
            send_reply(chat_id, f"Voice replies on (voice: {state.get('voice_name', 'Helio')}). I'll send a voice message with each reply.")
            return True
        if a:
            state["voice_name"] = a
            state["voice_on"] = True
            save_state(state)
            send_reply(chat_id, f"Voice replies on with voice '{a}'. I'll send a voice message with each reply.")
            return True
        # No arg: toggle.
        state["voice_on"] = not state.get("voice_on", False)
        save_state(state)
        if state["voice_on"]:
            send_reply(chat_id, f"Voice replies on (voice: {state.get('voice_name', 'Helio')}). I'll send a voice message with each reply.")
        else:
            send_reply(chat_id, "Voice replies off. I'll answer in text only.")
        return True
    if cmd == "voices":
        try:
            params = {"limit": 20}
            if arg:
                params["text"] = arg
            qs = urllib.parse.urlencode(params)
            data = muse_get(f"/muse/voices?{qs}", timeout=30)
            note_browser_up(state)
            voices = data.get("voices", []) if isinstance(data, dict) else []
            if not voices:
                send_reply(chat_id, f"No voices matching '{arg}'." if arg else "No voices found.")
                return True
            lines = []
            for v in voices[:20]:
                lines.append(f"{v.get('name')} — {v.get('gender', '')} {v.get('accent', '')}, {v.get('tone', '')}".strip())
            total = data.get("count", len(voices))
            send_reply(chat_id, f"Voices ({total} match" + ("es" if total != 1 else "") + f"):\n" + "\n".join(lines) + "\n\nUse /voice <name> to switch.")
        except Exception as e:
            send_reply(chat_id, f"Couldn't list voices: {e}")
        return True
    if cmd == "image":
        if not arg:
            send_reply(chat_id, "Usage: /image <description> — e.g. /image a golden retriever puppy in a field at sunset")
            return True
        try:
            tg_call("sendChatAction", {"chat_id": chat_id, "action": "upload_photo"}, timeout=15)
        except Exception:
            pass
        try:
            data = muse_post("/muse/image", {"prompt": arg}, timeout=300)
            note_browser_up(state)
            photo = data.get("file")
            if not photo or not os.path.exists(photo):
                send_reply(chat_id, f"Image generation failed — no file came back: {data}")
                return True
            caption = data.get("reply", "")[:500] if data.get("reply") else None
            try:
                send_photo(chat_id, photo, caption=caption)
                log.info("Image sent in chat %s (%d bytes)", chat_id, data.get("bytes", 0))
            finally:
                # Round 4: the generated file was never deleted — one
                # leaked file per /image call.
                try:
                    os.unlink(photo)
                except OSError:
                    pass
        except Exception as e:
            log.error("Image generation failed: %s", e)
            send_reply(chat_id, f"Sorry, image generation failed: {e}")
        return True
    if cmd == "review":
        try:
            data = muse_get("/muse/approval", timeout=30)
            note_browser_up(state)
            text = (data or {}).get("approval")
            if text:
                display = _approval_display(data)
                send_reply(chat_id, display + "\n\nReply /approve to allow it, /always_allow to always allow it, or /deny to refuse.", reply_markup=approval_keyboard())
                # Also DM the owner the Web App approval button. Best-effort.
                try:
                    send_webapp_approval_button(display[:2000])
                except Exception as e:
                    log.warning("Web App approval button (/review) failed: %s", e)
            else:
                clear_webapp_approval_dedupe()
                send_reply(chat_id, "Nothing waiting for review right now.")
        except Exception as e:
            send_reply(chat_id, f"Couldn't check for approvals: {e}")
        return True
    canonical_cmd = _APPROVAL_CMD_ALIASES.get(cmd)
    if canonical_cmd:
        cmd = canonical_cmd
        always = cmd == "always-allow"
        approve = cmd != "deny"
        # ONE approval process: the shared shim_decide classification and
        # wording (same as the Web App form and the control panel). The
        # follow-up read after a successful decide is shared too.
        # Serialized + deduped (see _DECIDE_LOCK above): concurrent
        # /approve + button taps collapse into one shim decide. The
        # dedupe key includes the approval's stable signature, read
        # best-effort first — a failed read falls back to the cmd-only
        # behaviour rather than blocking the decide.
        sig = None
        cur = None
        try:
            cur = muse_get("/muse/approval", timeout=15)
            sig = shim_decide.approval_signature(
                ((cur or {}).get("approval") or ""))
        except Exception:
            sig = None
        with _DECIDE_LOCK:
            if (sig and _LAST_DECIDE_OK["cmd"] == cmd
                    and _LAST_DECIDE_OK.get("sig") == sig
                    and time.time() - _LAST_DECIDE_OK["at"] < _DECIDE_DEDUPE_S):
                send_reply(chat_id, "Already decided that one just now — if a new approval has popped up, reply /approve again and I'll act on it.")
                return True
            if always:
                # Always goes through the shared fallback (see
                # shim_decide): Muse's scheduled-task review dialog has
                # no Always button, so a bare always decide would fail
                # nobutton and decide nothing. The helper records the
                # always-allow and decides the current card once instead.
                # The card read's title/details (when the card carries
                # them) scope the record too.
                _extra = "\n".join(
                    s for s in ((cur or {}).get("title"),
                                (cur or {}).get("details"))
                    if isinstance(s, str) and s.strip())
                ok, kind, detail, info = shim_decide.decide_user_always(
                    _daemon_bot_id(), ((cur or {}).get("approval") or ""),
                    lambda a, al: shim_decide.call_shim_decide(
                        MUSE_SHIM_URL + "/muse/decide", a, al, timeout=60),
                    OWNER_ID, "daemon", _extra)
            else:
                ok, kind, detail = shim_decide.call_shim_decide(
                    MUSE_SHIM_URL + "/muse/decide", approve, always, timeout=60)
                info = {"fallback_once": False, "note": ""}
            if ok:
                _LAST_DECIDE_OK.update({"cmd": cmd, "sig": sig, "at": time.time()})
        if ok:
            note_browser_up(state)
            clear_webapp_approval_dedupe()
            action = "Always allowed" if always else "Approved" if approve else "Denied"
            reply = action + "."
            if info.get("note"):
                reply += " " + info["note"]
            send_reply(chat_id, reply)
            # Muse resumes after a decision; fetch what it says next.
            # A failed/empty read never undoes the decide.
            for m in shim_decide.followup_read(MUSE_SHIM_URL + "/muse/read", timeout=60):
                send_reply(chat_id, m[:4000])
            log.info("Approval %s in chat %s", cmd, chat_id)
        elif kind == "nobutton":
            msg = shim_decide.nobutton_message(detail)
            # Card present but no matching button (e.g. a Review-only
            # card): show the card itself so the owner sees what it says
            # and what to do, instead of only the error line. Best-effort;
            # a failed re-read never hides the original reason.
            try:
                card_data = muse_get("/muse/approval", timeout=15)
                card = ((card_data or {}).get("approval") or "").strip()
                if card:
                    msg += "\n\nThe card says:\n" + card[:800]
                    msg += ("\n\nIts buttons don't include an Approve/Deny option "
                            "— open it in the Muse Web UI to act on it.")
            except Exception as re_e:
                log.warning("Card re-read after decide failure failed: %s", re_e)
            send_reply(chat_id, msg)
            log.info("Approval %s nobutton in chat %s: %s", cmd, chat_id, detail)
        elif kind == "expired":
            send_reply(chat_id, shim_decide.expired_message())
            log.info("Approval %s expired in chat %s", cmd, chat_id)
        else:  # error
            send_reply(chat_id, shim_decide.error_message(detail))
            log.error("Decide %s failed in chat %s: %s", cmd, chat_id, detail)
        return True
    return False


def chat_context_header(update):
    """Short header telling Muse which Telegram chat this turn is in.

    2026-11-17: the owner flagged a group check-in reply that read like a
    DM to them. Root cause: classify() knew the chat type but dropped it —
    muse_chat() only ever got the raw user text, so Muse had no way to
    know whether it was answering in the group (whole crew watching) or
    in a one-on-one DM with the owner. Every Muse turn now gets this header
    first, so group replies read like group replies, not DMs.
    """
    msg = update.get("message") or update.get("edited_message") or update.get("channel_post") or {}
    chat = msg.get("chat", {})
    sender = msg.get("from", {})
    chat_type = chat.get("type", "")
    if chat_type == "private":
        return ("[Chat context: private DM with the owner. You are talking "
                "one-on-one with the owner — reply like a DM.]\n\n")
    sender_name = sender.get("first_name", "") or sender.get("username", "") or "someone"
    sender_handle = f" (@{sender['username']})" if sender.get("username") else ""
    title = chat.get("title", "") or "the group"
    return (f"[Chat context: group chat '{title}' — you are replying in "
            f"the group to the whole crew (the owner and the other bots), "
            f"not DMing the owner one-on-one. Write like a "
            f"group reply. This message is from "
            f"{sender_name}{sender_handle}.]\n\n")


# Edits older than this many seconds are ignored (stale edit guard, fix #11).
EDIT_RECENCY_WINDOW_S = 600


def classify(update):
    """
    Decide what to do with an update.
    Returns ("ignore", None) or ("command", (chat_id, cmd, arg)) or
    ("prompt", (chat_id, prompt, files)) where files is a list of local
    paths to attach (already downloaded, caller deletes them).
    """
    cb = update.get("callback_query")
    if cb:
        msg = cb.get("message") or {}
        chat = msg.get("chat", {})
        return ("callback", (chat.get("id"), cb.get("id"), msg.get("message_id"), cb.get("data") or "", (cb.get("from") or {}).get("id")))
    msg = update.get("message") or update.get("edited_message")
    if not msg and update.get("channel_post"):
        # Channels get their own isolated thread too, but only when the
        # operator opts in: every channel post would otherwise trigger
        # a turn (and a bot-authored post could loop).
        if os.environ.get("TG_CHANNEL_TURNS", "").strip().lower() not in ("1", "true", "yes", "on"):
            return ("ignore", None)
        msg = update["channel_post"]
    if not msg:
        return ("ignore", None)
    # Stale-edit guard: only act on edits made within the recency window.
    # Brand-new messages (update["message"]) never enter this branch.
    if update.get("edited_message") is not None:
        edit_date = msg.get("edit_date")
        if not edit_date or (time.time() - edit_date) > EDIT_RECENCY_WINDOW_S:
            log.info(
                "Ignoring stale edit (edit_date=%s, window=%ss)",
                edit_date, EDIT_RECENCY_WINDOW_S,
            )
            return ("ignore", None)
    sender = msg.get("from", {})
    if sender.get("is_bot"):
        return ("ignore", None)
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "")
    text = msg.get("text", "") or msg.get("caption", "") or ""
    if chat_type == "private":
        if sender.get("id") != OWNER_ID:
            log.info("Ignoring DM from non-owner %s", sender.get("id"))
            return ("ignore", None)
    elif chat_type == "channel":
        pass  # channel post, opt-in checked above; no mention possible
    else:
        # Group / supergroup: only when @mentioned by full username OR short alias.
        # Text-based (like the old bridge) so a typed "@Example" with no mention
        # entity still wakes the bot.
        mentioned = mentions_me(text)
        if not mentioned:
            # Fallback: Telegram text_mention entities (no "@name" in the body).
            for ent in msg.get("entities", []) + msg.get("caption_entities", []):
                if ent.get("type") != "text_mention":
                    continue
                uname = ((ent.get("user") or {}).get("username") or "").lower()
                if uname and uname in _MENTION_NAMES_LOWER:
                    mentioned = True
                    break
        if not mentioned:
            return ("ignore", None)
        # Strip every @username / @alias mention from the text before processing.
        text = MENTION_ME_RE.sub("", text).strip()

    # Commands (text starting with /).
    if text.startswith("/"):
        parts = text[1:].split(None, 1)
        cmd_target = parts[0].split("@", 1)
        cmd = cmd_target[0].lower()
        target = cmd_target[1] if len(cmd_target) > 1 else ""
        if target and target.lower() != BOT_USERNAME.lower():
            return ("ignore", None)
        arg = parts[1].strip() if len(parts) > 1 else ""
        return ("command", (chat_id, cmd, arg))

    # Voice note.
    voice = msg.get("voice")
    if voice:
        return ("voice", (chat_id, voice.get("file_id"), msg.get("message_id")))

    # Photo (largest size) or document, with optional caption as the prompt.
    files = []
    photo = msg.get("photo")
    if photo:
        biggest = max(photo, key=lambda p: p.get("file_size", 0))
        files.append(("photo", biggest.get("file_id")))
    doc = msg.get("document")
    if doc:
        files.append(("document", doc.get("file_id")))
    if files:
        prompt = text if text else "What do you see in this?"
        return ("media", (chat_id, prompt, files, msg.get("message_id")))

    if not text:
        return ("ignore", None)
    return ("prompt", (chat_id, text, [], msg.get("message_id")))


def queued_prompt_batch(updates, current_index, chat_id, route_key=None):
    """Collect consecutive text prompts for one chat into one Muse turn."""
    batch = []
    consumed_ids = set()
    result = updates.get("result", [])
    for update in result[current_index:]:
        kind, data = classify(update)
        if kind != "prompt" or data[0] != chat_id or len(batch) >= DM_BATCH_MAX:
            break
        if route_key is not None and _route_meta(update)["key"] != route_key:
            break  # topics never batch across isolation boundaries
        consumed_ids.add(update["update_id"])
        batch.append((update["update_id"] + 1, data[1], data[3]))
    return batch, consumed_ids


def process_voice_turn(update, chat_id, file_id, message_id, next_offset, state,
                       followup_prompts=None, extra_offsets=None):
    """Voice-note turn worker (round 7: off the poll loop, per-chat FIFO shard)."""
    voice_started = time.time()
    log.info("Voice note in chat %s, transcribing...", chat_id)
    try:
        transcript = transcribe_voice(file_id)
    except Exception as e:
        log.error("transcription failed: %s", e)
        # Round 4: only consume the update if the user
        # actually got the error note — a failed send
        # used to swallow the voice note silently.
        if send_reply(chat_id, "Sorry — I couldn't transcribe that voice note. Try sending it as text."):
            _mark_offsets_done(state, [next_offset] + list(extra_offsets or []))
        return
    if not transcript:
        if send_reply(chat_id, "I couldn't hear anything in that voice note."):
            _mark_offsets_done(state, [next_offset] + list(extra_offsets or []))
        return
    log.info("Voice transcript (%d chars): %r", len(transcript), transcript[:150])
    prompt = chat_context_header(update) + f"[voice note] {transcript}"
    if followup_prompts:
        # Same-poll voice+text coalescing: one turn, one reply, instead
        # of serial turns stacking queue latency (live 2026-12-21:
        # voice 51.5s then text ack->reply 70.2s, separate replies).
        prompt += ("\n\nThe user also sent these messages right after "
                   "the voice note. Answer everything in one coherent "
                   "reply:\n\n" + "\n\n".join(
                       f"[Message {i}]\n{t}"
                       for i, t in enumerate(followup_prompts, 1)))
        log.info("Batching voice note + %d follow-up prompt(s) in chat %s",
                 len(followup_prompts), chat_id)
    muse_ok = False
    # Round 4: the text path generates a per-turn token
    # (Fix 5) so a late real reply is not preceded by a
    # false sorry; voice/media never did, so a muse_wait
    # failure always sent the sorry even when the relay
    # was about to deliver the real reply.
    turn_token = uuid.uuid4().hex[:12]
    try:
        # Main loop: same 300s bound as the old blocking call,
        # so a long voice turn never stalls Telegram polling
        # longer than before; the pending-turn relay handoff
        # delivers the late reply.
        # Reserve the turn before calling Muse so another update
        # cannot start a competing turn for this chat.
        turn_entry = _chat_thread_entry(state, chat_id, _route_meta(update))
        turn_chat = turn_entry.get("chat")
        new_thread = turn_entry.get("new_thread", False)
        turn_entry["new_thread"] = False
        save_state(state)
        stream_out = {}
        bubbles, completed = muse_turn_bubbles(
            prompt,
            new_thread=new_thread,
            chat=turn_chat,
            state=state,
            chat_id=chat_id, route_key=_route_meta(update)["key"],
            budget_s=300,
            turn_token=turn_token,
            stream_out=stream_out, reply_to_message_id=message_id,
        )
        muse_ok = completed
    except Exception as e:
        log.error("MUSE_MCP call failed: %s", e)
        if _relay_pending_turn_matches(state, chat_id, turn_token):
            bubbles = []
            log.info("Skipping sorry fallback: pending-turn marker with token %s matches; the real reply will arrive via the relay.", turn_token)
        else:
            bubbles = ["Sorry — I had trouble reaching Muse just now. Try again in a moment."]
    delivered = deliver_bubbles(chat_id, bubbles, message_id, stream_out=locals().get('stream_out'))
    reply = "\n\n".join(delivered)
    for b in delivered:
        suppress_relay_reply(state, b)
    if delivered and len(delivered) == len([b for b in bubbles if str(b or "").strip()]):
        _mark_offsets_done(state, [next_offset] + list(extra_offsets or []))
    elif muse_ok and not [b for b in bubbles if str(b or "").strip()]:
        # Round 4: completed turn, no text bubbles
        # (e.g. approval-only) — update is done.
        _mark_offsets_done(state, [next_offset] + list(extra_offsets or []))
    if muse_ok:
        maybe_send_new_media(chat_id, state, chat_target=turn_chat, reply_text=reply)
    if delivered:
        maybe_send_voice(chat_id, reply, state)
        check_approval_note(chat_id)
    else:
        check_approval_note(chat_id)
        log.warning("Voice turn in chat %s produced no deliverable reply; offset not advanced (update will re-deliver on restart)",
                    chat_id)
    log.info("Replied to voice note in chat %s (%d chars, took %.1fs)", chat_id, len(reply),
             time.time() - voice_started)
    return


def process_media_turn(update, chat_id, prompt, files, message_id, next_offset, state):
    """Media turn worker (round 7: off the poll loop, per-chat FIFO shard)."""
    media_started = time.time()
    log.info("Media (%d files) in chat %s", len(files), chat_id)
    local_paths = []
    muse_ok = False
    # Round 4: per-turn token, as in the voice path
    # above (Fix 5 sorry suppression).
    turn_token = uuid.uuid4().hex[:12]
    try:
        for _kind, file_id in files:
            local_paths.append(tg_download_file(file_id))
        # Main loop: same 300s bound as the old blocking call,
        # so a long media turn never stalls Telegram polling
        # longer than before; the pending-turn relay handoff
        # delivers the late reply.
        # Reserve the turn before calling Muse so another update
        # cannot start a competing turn for this chat.
        turn_entry = _chat_thread_entry(state, chat_id, _route_meta(update))
        turn_chat = turn_entry.get("chat")
        new_thread = turn_entry.get("new_thread", False)
        turn_entry["new_thread"] = False
        save_state(state)
        stream_out = {}
        bubbles, completed = muse_turn_bubbles(
            chat_context_header(update) + prompt,
            new_thread=new_thread,
            chat=turn_chat,
            files=local_paths,
            state=state,
            chat_id=chat_id, route_key=_route_meta(update)["key"],
            budget_s=300,
            turn_token=turn_token,
            stream_out=stream_out, reply_to_message_id=message_id,
        )
        muse_ok = completed
    except Exception as e:
        log.error("MUSE_MCP media call failed: %s", e)
        if _relay_pending_turn_matches(state, chat_id, turn_token):
            bubbles = []
            log.info("Skipping sorry fallback: pending-turn marker with token %s matches; the real reply will arrive via the relay.", turn_token)
        else:
            bubbles = ["Sorry — I had trouble reaching Muse just now. Try again in a moment."]
    finally:
        for p in local_paths:
            try:
                os.unlink(p)
            except OSError:
                pass
    delivered = deliver_bubbles(chat_id, bubbles, message_id, stream_out=locals().get('stream_out'))
    reply = "\n\n".join(delivered)
    for b in delivered:
        suppress_relay_reply(state, b)
    if delivered and len(delivered) == len([b for b in bubbles if str(b or "").strip()]):
        _mark_offsets_done(state, next_offset)
    elif muse_ok and not [b for b in bubbles if str(b or "").strip()]:
        # Round 4: completed turn, no text bubbles
        # (e.g. approval-only) — update is done.
        _mark_offsets_done(state, next_offset)
    if muse_ok:
        maybe_send_new_media(chat_id, state, chat_target=turn_chat, reply_text=reply)
    if delivered:
        maybe_send_voice(chat_id, reply, state)
        check_approval_note(chat_id)
    else:
        check_approval_note(chat_id)
        log.warning("Media turn in chat %s produced no deliverable reply; offset not advanced (update will re-deliver on restart)",
                    chat_id)
    log.info("Replied to media in chat %s (%d chars, took %.1fs)", chat_id, len(reply),
             time.time() - media_started)
    return


def process_text_turn(chat_id, prompt, message_id, batch_offset, prompts,
                      voice_once, new_thread, chat, state, received_at=0.0, ack_at=0.0, batch_offsets=None, route_key=None):
    """Finish a text turn outside the poll loop so commands stay responsive.

    received_at/ack_at (epoch seconds, 0 = unknown) are for the P1 latency
    log line (2026-12-01): recv->ack is how long the ack took after the
    Telegram batch arrived, ack->reply is the turn itself, total is what
    the user waited. Without these numbers the next stall is invisible.
    """
    turn_token = uuid.uuid4().hex[:12]
    native_path = False
    first_update_id = (batch_offsets[0] - 1) if batch_offsets else None

    stream_out = {}

    def _browser_turn():
        try:
            # No streaming under native race: a streamed partial would
            # already be visible if the native reply won.
            _race = (_native_race_enabled() and not voice_once
                     and not new_thread and chat is None)
            bubbles, completed = muse_turn_bubbles(
                prompt, new_thread=new_thread, chat=chat, state=state,
                chat_id=chat_id, turn_token=turn_token, route_key=route_key,
                stream_out=None if _race else stream_out,
                reply_to_message_id=message_id)
            return {"ok": bool(completed and bubbles),
                    "bubbles": bubbles, "muse_ok": completed}
        except Exception as e:
            log.error("MUSE_MCP call failed: %s", e)
            if _relay_pending_turn_matches(state, chat_id, turn_token):
                log.info("Skipping sorry fallback: pending-turn marker "
                         "matches; real reply arrives via relay.")
                return {"ok": False, "bubbles": [], "muse_ok": False}
            return {"ok": False, "muse_ok": False, "error": str(e),
                    "bubbles": ["Sorry \u2014 I had trouble reaching Muse "
                                "just now. Try again in a moment."]}

    def _native_turn():
        nat = _native_attempt(chat_id, prompt, voice_once, new_thread,
                              chat, batch_offset, prompts, received_at,
                              ack_at, first_update_id)
        if nat.get("timings"):
            _timing("native_stages", message_id, task_id=nat["task_id"],
                    **{k: v for k, v in nat["timings"].items()
                       if isinstance(v, (int, float))})
        return {"ok": nat["action"] == "native" and bool(nat["bubbles"]),
                "bubbles": nat["bubbles"], "muse_ok": nat["action"] == "native",
                "nat": nat}

    race = (_native_race_enabled() and not voice_once
            and not new_thread and chat is None)
    muse_ok = False
    bubbles = []
    nat = {"action": "browser", "task_id": None, "intake": None,
           "published": False, "timings": None}
    if race:
        outcome = _first_reply_wins(_native_turn, _browser_turn)
        native_outcome = outcome.get("native") or {}
        nat = native_outcome.get("nat") or nat
        if nat["action"] == "already" and outcome["winner"] is None:
            log.info("native intake: %s already delivered; skipping resend",
                     nat["task_id"])
            _mark_offsets_done(
                state, batch_offsets if batch_offsets is not None else range(
                    batch_offset - len(prompts) + 1, batch_offset + 1))
            return
        bubbles = outcome["bubbles"] or []
        muse_ok = outcome["muse_ok"]
        native_path = outcome["winner"] == "native"
        if outcome["winner"] == "browser" and nat.get("published"):
            # Native may still land; mark delivered so a redelivery
            # dedups instead of sending a second reply.
            try:
                if nat["intake"] is not None and nat["task_id"]:
                    nat["intake"].mark_delivered(nat["task_id"], "browser-race")
            except Exception:
                log.exception("native race: mark_delivered failed")
        _timing("race_result", message_id, winner=outcome["winner"] or "none")
    else:
        native_outcome = _native_turn()
        nat = native_outcome["nat"]
        if nat["action"] == "already":
            log.info("native intake: %s already delivered; skipping resend",
                     nat["task_id"])
            _mark_offsets_done(
                state, batch_offsets if batch_offsets is not None else range(
                    batch_offset - len(prompts) + 1, batch_offset + 1))
            return
        if nat["action"] == "native":
            bubbles = nat["bubbles"]
            muse_ok = True
            native_path = True
        else:
            browser_outcome = _browser_turn()
            bubbles = browser_outcome["bubbles"]
            muse_ok = browser_outcome["muse_ok"]
            if nat["published"] and nat["intake"] is not None and nat["task_id"]:
                try:
                    late_reply = nat["intake"].check_late(nat["task_id"])
                except Exception:
                    log.exception("native intake: check_late failed for %s",
                                  nat["task_id"])
                    late_reply = None
                _streamer = stream_out.get("streamer")
                if late_reply and not (_streamer is not None and _streamer.has_messages()):
                    log.info("native intake: late native reply won (%s)",
                             nat["task_id"])
                    bubbles = [late_reply]
                    muse_ok = True
                    native_path = True
                    try:
                        nat["intake"].mark_delivered(nat["task_id"])
                    except Exception:
                        log.exception("native intake: mark_delivered failed")
    reply_at = 0.0
    try:
        sent_at = []
        delivered = deliver_bubbles(chat_id, bubbles, message_id,
                                    stream_out=stream_out,
                                    sent_at_out=sent_at)
        bubbles_total = len([b for b in bubbles if str(b or "").strip()])
        if delivered and sent_at:
            # reply_sent = first bubble accepted by Telegram (first
            # user-visible reply), not after later bubbles/voice/media.
            reply_at = sent_at[0]
            _timing("reply_sent", message_id, at=reply_at,
                    chat_id=chat_id, native_path=native_path,
                    bubbles_delivered=len(delivered),
                    bubbles_total=bubbles_total,
                    partial=len(delivered) < bubbles_total,
                    last_sent_at=sent_at[-1])
            # Alias for watchdog consumers keyed on telegram_sent.
            _timing("telegram_sent", message_id, at=reply_at,
                    chat_id=chat_id, native_path=native_path)
        elif bubbles_total:
            _timing("reply_failed", message_id, chat_id=chat_id,
                    native_path=native_path,
                    bubbles_delivered=0, bubbles_total=bubbles_total)
        reply = "\n\n".join(delivered)
        _suppress_relay_replies(state, delivered)
        if delivered and len(delivered) == len([b for b in bubbles if str(b or "").strip()]):
            # batch_offsets carries exact processed ids; range fallback assumes consecutive ids
            if batch_offsets is not None:
                _mark_offsets_done(state, batch_offsets)
            else:
                _mark_offsets_done(state, range(batch_offset - len(prompts) + 1, batch_offset + 1))
        elif muse_ok and not [b for b in bubbles if str(b or "").strip()]:
            # Round 4: the turn completed but produced no text bubbles
            # (e.g. approval-only turn). Nothing to deliver, so the
            # update is done — holding the offset would replay the
            # whole prompt on restart.
            if batch_offsets is not None:
                _mark_offsets_done(state, batch_offsets)
            else:
                _mark_offsets_done(state, range(batch_offset - len(prompts) + 1, batch_offset + 1))
        if muse_ok and not native_path:
            maybe_send_new_media(chat_id, state, chat_target=chat, reply_text=reply)
        if delivered:
            maybe_send_voice(chat_id, reply, state, voice_once=voice_once)
            check_approval_note(chat_id)
        else:
            if native_path:
                # Known edge: intake marked the task delivered before
                # this Telegram send; offsets stay put but redelivery
                # dedup will skip the resend.
                log.error("native intake: Telegram send failed for %s; reply may be lost", nat["task_id"])
            else:
                check_approval_note(chat_id)
            log.warning("Text turn in chat %s produced no deliverable reply; offset not advanced (update will re-deliver on restart)",
                        chat_id)
        latency = ""
        if received_at:
            # ack->reply ends at first reply bubble sent, not after
            # voice/media/approval-note sends below the reply.
            done_at = reply_at or time.time()
            latency = (" recv->ack %.1fs ack->reply %.1fs total %.1fs"
                       % (max(0.0, ack_at - received_at) if ack_at else -1.0,
                          max(0.0, done_at - ack_at) if ack_at else -1.0,
                          max(0.0, done_at - received_at)))
        log.info(
            "Replied in chat %s (%d chars, %d prompt(s)%s)",
            chat_id, len(reply), len(prompts), latency,
        )
    except Exception as e:
        log.error("post-turn delivery failed: %s", e)
        # Delivery failed after the Muse call succeeded: the turn's
        # future would otherwise complete normally and the done
        # callback (and /status) would stay green. Mark Muse status
        # failed here so the failure is visible. The Muse-call failure
        # path above is untouched (it already handles status).
        _MUSE_STATUS.update({"ok": False, "error": str(e)[:200],
                             "error_at": int(time.time())})
        try:
            send_reply(chat_id, "Sorry — I had trouble sending the reply just now. Try again in a moment.")
        except Exception as e2:
            log.error("post-turn fallback reply failed: %s", e2)


def main():
    if not TELEGRAM_TOKEN:
        log.error("TELEGRAM_BOT_TOKEN is not set. Refusing to start.")
        sys.exit(1)
    if not BOT_USERNAME:
        log.error("BOT_USERNAME is not set. Refusing to start.")
        sys.exit(1)
    if not MUSE_SHIM_URL:
        log.error("MUSE_SHIM_URL is not set. Refusing to start.")
        sys.exit(1)
    state = load_state()
    offset = state["offset"]
    # Persist the state once at startup so browser_state (and any
    # other new fields) is on disk even before the first turn.
    save_state(state)
    # On-demand browsers: the browser closes after MUSE_IDLE_TIMEOUT
    # seconds with no handled message, and restarts on the next one.
    last_activity = time.time()
    log.info("Daemon starting. offset=%s shim=%s voice_on=%s voice=%s idle_timeout=%ss browser_state=%s",
             offset, MUSE_SHIM_URL, state.get("voice_on"), state.get("voice_name"),
             MUSE_IDLE_TIMEOUT, state.get("browser_state", "up"))
    me = tg_call("getMe")
    log.info("Bot identity: @%s id=%s", me["result"]["username"], me["result"]["id"])
    try:
        set_bot_commands()
    except Exception as e:
        log.warning("setMyCommands failed (menu may be stale): %s", e)

    try:
        set_chat_menu_button()
    except Exception as e:
        log.warning("setChatMenuButton failed (menu button may be stale): %s", e)
    write_status(state)
    browser_up = wait_for_browser(timeout=60)
    if not browser_up:
        log.warning("Browser is not up after 60s; skipping baseline. Relay starts untrusted.")
    if browser_up:
        # v3 baseline: retry until the transcript actually renders. A single
        # cold read can return 0 messages (transcript not rendered yet) and
        # that 0 both marks nothing AND overwrites the driver's delta counter
        # to 0, so the whole transcript later re-surfaces one stale message
        # per poll (seen live 22:05:34: "(0 messages, 0 new)", followed by
        # singleton forwards at 22:13, 22:26, 22:35, 23:09, 23:18). Keep
        # reading until a read adds no new digests after at least one
        # confirming read (caught up with the rendered transcript), bounded
        # to 4 attempts with 5s between them. If every attempt sees nothing,
        # say so loudly and leave the relay clock unstamped so the first
        # batch is still treated as untrusted.
        _baseline_seen = 0
        _baseline_added = 0
        _baseline_attempts = 0
        try:
            forwarded = state.get("relay_forwarded", [])
            forwarded_set = set(forwarded)
            for _attempt in range(4):
                if _attempt:
                    time.sleep(5)
                _baseline_attempts = _attempt + 1
                data = muse_get("/muse/read", timeout=90)
                # Baseline: record every message currently in the main chat as
                # already-forwarded, so the relay only forwards messages that
                # arrive AFTER this daemon starts. Without this, a restart
                # re-forwards old messages in a burst (the driver's
                # _lastDeltaCount resets to 0 on restart, so /muse/read returns
                # the whole transcript as "new").
                msgs = data.get("messages", []) if isinstance(data, dict) else []
                _baseline_seen += len(msgs)
                _added = 0
                for text in msgs:
                    text = str(text or "").strip()
                    if not text:
                        continue
                    digest = text_digest(str(text))
                    if digest not in forwarded_set:
                        forwarded_set.add(digest)
                        forwarded.append(digest)
                        _added += 1
                _baseline_added += _added
                state["relay_forwarded"] = forwarded[-500:]
                if isinstance(data, dict) and data.get("threadUrl"):
                    state["relay_thread_url"] = data.get("threadUrl")
                save_state(state)
                if _added == 0 and _baseline_seen > 0 and _attempt >= 1:
                    break
            if _baseline_seen:
                # v2: stamp the relay clock — this read succeeded, so the next
                # relay read measures its gap from here.
                state["relay_last_ok_at"] = int(time.time())
                save_state(state)
                log.info("Muse main-chat delta baseline established (%d messages, %d new, %d attempts)",
                         _baseline_seen, _baseline_added, _baseline_attempts)
            else:
                log.warning("Muse main-chat delta baseline EMPTY after %d attempts "
                            "(cold browser, transcript not rendered, or genuinely "
                            "empty) — relay starts untrusted; old messages may "
                            "re-surface as stale singletons", _baseline_attempts)
        except Exception as e:
            log.warning("Muse main-chat delta baseline failed: %s", e)
    # P1 latency (2026-12-01): how long the previous poll cycle took to
    # process, and when the current batch arrived. The long-poll itself
    # waits up to 30s for updates (idle, not blocking), so the check at
    # the top of the loop measures processing only: time from the last
    # batch's arrival to this cycle's start. Over 90s means something
    # blocked polling (a voice/media turn runs inline in this loop,
    # bounded at 300s) - log it with a number instead of leaving another
    # silent stall with no error trail.
    _batch_received_at = 0.0
    _batch_count = 0
    # Round 4: highest update_id delivered so far (gap-fill below).
    _prev_max_id = int(state.get("offset", 0) or 0)
    while True:
        _now = time.time()
        if _batch_received_at and _now - _batch_received_at > 90:
            log.warning("Previous poll cycle took %.1fs (>90s) to process %d update(s) - polling was blocked",
                        _now - _batch_received_at, _batch_count)
        try:
            updates = tg_call(
                "getUpdates",
                {"offset": offset, "timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query", "my_chat_member", "channel_post"]},
                timeout=POLL_TIMEOUT + 15,
            )
        except urllib.error.HTTPError as e:
            log.warning("getUpdates HTTP %s: %s", e.code, e.read()[:200])
            _POLL_STATUS.update({"ok": False, "at": int(time.time())})
            write_status(state)
            time.sleep(5)
            continue
        except Exception as e:
            log.warning("getUpdates failed: %s", e)
            _POLL_STATUS.update({"ok": False, "at": int(time.time())})
            write_status(state)
            time.sleep(5)
            continue

        _POLL_STATUS.update({"ok": True, "at": int(time.time()),
                             "pending": len(updates.get("result", []))})
        _batch_received_at = time.time()
        _batch_count = len(updates.get("result", []))
        write_status(state)
        # Relay runs OFF the ack path: it polls the shim (seconds when
        # the browser is busy) and used to sit between getUpdates
        # returning and the user's ack/typing, adding ~2.7s median
        # recv->ack latency (timings.jsonl, Dec 2026). Ack first,
        # relay in a guarded background thread; a failed relay poll
        # must never take down Telegram polling either.
        _relay_deltas_async(state)
        batched_update_ids = set()
        _poison_unparsed = False
        for update_index, update in enumerate(updates.get("result", [])):
            if not isinstance(update, dict):
                log.error("non-dict update entry in batch: %r", update)
                _poison_unparsed = True
                continue
            update_id = update.get("update_id")
            if not isinstance(update_id, int):
                log.error("update missing usable update_id: %r", update)
                _poison_unparsed = True
                continue
            next_offset = update_id + 1
            if update_id in batched_update_ids:
                continue
            # Do NOT persist the offset until the reply has been sent.
            # 2026-11-16: the offset was saved before handling, so
            # restarting the daemon mid-turn (e.g. to deploy a fix)
            # dropped that turn's reply for good — Telegram never
            # re-delivers a consumed update. Keep the offset in memory
            # for this process (offset/next_offset) and only write it
            # to state.json after send_reply, so a restart re-polls
            # the unanswered update and the reply gets delivered.
            offset = next_offset
            try:
                if update.get("my_chat_member"):
                    _mcm = update["my_chat_member"]
                    _cid = (_mcm.get("chat") or {}).get("id")
                    _status = ((_mcm.get("new_chat_member") or {}).get("status") or "")
                    if _cid is not None:
                        with _STATE_LOCK:
                            _e = _chat_thread_entry(state, _cid, _route_meta({"message": {"chat": _mcm.get("chat") or {}}}))
                            if _status in ("left", "kicked"):
                                _e["archived"] = True
                                log.info("isolation: bot %s chat %s; thread archived", _status, _cid)
                            save_state(state)
                    _mark_offsets_done(state, next_offset)
                    continue
                kind, data = classify(update)
                if kind == "ignore":
                    _mark_offsets_done(state, next_offset)
                    continue
                if kind == "callback":
                    chat_id, callback_id, message_id, cb_data, from_id = data
                    log.info("Callback query %r in chat %s", cb_data, chat_id)
                    try:
                        handle_callback_query(cb_data, chat_id, message_id, callback_id, from_id, state)
                    except Exception as e:
                        log.error("callback query failed: %s", e)
                    _mark_offsets_done(state, next_offset)
                    last_activity = time.time()
                    continue
                inbound_message = update.get("message") or update.get("edited_message") or {}
                react_to_inbound_async(
                    chat_id=inbound_message.get("chat", {}).get("id"),
                    message_id=inbound_message.get("message_id"))

                if kind == "command":
                    chat_id, cmd, arg = data
                    log.info("Command /%s %s in chat %s", cmd, arg, chat_id)
                    try:
                        if not handle_command(cmd, arg, chat_id, state):
                            send_reply(chat_id, f"Unknown command /{cmd}. Try /help.")
                    except Exception as e:
                        log.error("command /%s failed: %s", cmd, e)
                        send_reply(chat_id, f"Sorry, /{cmd} hit an error: {e}")
                    _mark_offsets_done(state, next_offset)
                    last_activity = time.time()
                    continue

                if kind == "voice":
                    chat_id, file_id, message_id = data
                    _send_ack(chat_id, message_id, 1, _batch_received_at,
                              msg_date=inbound_message.get("date"))
                    # Same-poll follow-up texts from this chat coalesce
                    # into the voice turn (one reply). Texts arriving in
                    # a LATER poll while the voice turn runs still queue
                    # serially — merging those would need a debounce
                    # window delaying every turn; see report.
                    follow_batch, follow_ids = queued_prompt_batch(
                        updates, update_index + 1, chat_id,
                        route_key=_route_meta(update)["key"],
                    )
                    batched_update_ids.update(follow_ids)
                    followup_prompts = [t for _o, t, _m in follow_batch]
                    extra_offsets = [o for o, _t, _m in follow_batch]
                    for _o, _t, follow_mid in follow_batch:
                        react_to_inbound(chat_id, follow_mid)
                        _send_ack(chat_id, follow_mid, 1, _batch_received_at)
                    fut = _TURN_EXECUTOR.submit(
                        _route_meta(update)["key"], process_voice_turn,
                        update, chat_id, file_id, message_id, next_offset, state,
                        followup_prompts=followup_prompts,
                        extra_offsets=extra_offsets)
                    fut._tg_chat_id = chat_id
                    fut.add_done_callback(_turn_done_callback)
                    _TURN_FUTURES.append(fut)
                    last_activity = time.time()
                    continue

                if kind == "media":
                    chat_id, prompt, files, message_id = data
                    _send_ack(chat_id, message_id, 1, _batch_received_at,
                              msg_date=inbound_message.get("date"))
                    fut = _TURN_EXECUTOR.submit(
                        _route_meta(update)["key"], process_media_turn,
                        update, chat_id, prompt, files, message_id, next_offset, state)
                    fut._tg_chat_id = chat_id
                    fut.add_done_callback(_turn_done_callback)
                    _TURN_FUTURES.append(fut)
                    last_activity = time.time()
                    continue

                # Plain text prompt (supports a "voice " one-shot prefix).
                chat_id, text, _files, message_id = data
                batch, consumed_ids = queued_prompt_batch(
                    updates, update_index, chat_id,
                    route_key=_route_meta(update)["key"],
                )
                batched_update_ids.update(consumed_ids)
                batch_offsets = [o for o, _, _ in batch]
                if batch_offsets != list(range(batch_offsets[0], batch_offsets[-1] + 1)):
                    log.warning("Non-consecutive batch offsets: %s", batch_offsets)
                batch_offset = batch[-1][0]
                offset = batch_offset
                for _offset, _queued_text, queued_message_id in batch[1:]:
                    react_to_inbound(chat_id, queued_message_id)
                prompts = []
                voice_once = False
                for _offset, queued_text, _message_id in batch:
                    if queued_text.lower().startswith("voice ") and len(queued_text) > 6:
                        voice_once = True
                        queued_text = queued_text[6:].strip()
                    prompts.append(queued_text)
                if len(prompts) == 1:
                    prompt = prompts[0]
                    log.info("Replying in chat %s: %r (voice_once=%s)", chat_id, prompt[:120], voice_once)
                else:
                    prompt = (
                        "The user sent these messages in sequence. Answer all of them in one "
                        "coherent reply, preserving the order and addressing each request:\n\n"
                        + "\n\n".join(
                            f"[Message {i}]\n{queued_text}"
                            for i, queued_text in enumerate(prompts, 1)
                        )
                    )
                    log.info(
                        "Batching %d prompts in chat %s into one Muse turn",
                        len(prompts), chat_id,
                    )
                received_at = _batch_received_at
                # Verified ack: ack_sent stage only if Telegram
                # accepted the ack (see _send_ack). ack_at=0.0 on
                # failure, which journal latency renders as -1.0s.
                ack_at = _send_ack(
                    chat_id, message_id, len(prompts), received_at,
                    msg_date=inbound_message.get("date"))
                with _STATE_LOCK:
                    turn_entry = _chat_thread_entry(state, chat_id, _route_meta(update))
                    new_thread = turn_entry.get("new_thread", False)
                    chat = turn_entry.get("chat")
                    # Reserve /new for this prompt before the worker starts. This
                    # keeps a later prompt in its own fresh thread even while the
                    # previous worker is still using the shared browser.
                    turn_entry["new_thread"] = False
                    save_state(state)
                fut = _TURN_EXECUTOR.submit(
                    _route_meta(update)["key"], process_text_turn,
                    chat_id, chat_context_header(update) + prompt, message_id, batch_offset, prompts,
                    voice_once, new_thread, chat, state,
                    received_at, ack_at,
                    batch_offsets=batch_offsets,
                    route_key=_route_meta(update)["key"],
                )
                fut._tg_chat_id = chat_id  # D5: lets _turn_done_callback tell the user on worker death
                fut.add_done_callback(_turn_done_callback)
                _TURN_FUTURES.append(fut)
                last_activity = time.time()
            except Exception:
                log.error("failed handling update %s", update_id, exc_info=True)
                _mark_offsets_done(state, next_offset)
                last_activity = time.time()

        # Gap-fill (round 4): update_ids consumed by Telegram update
        # types excluded by allowed_updates (edited_message,
        # message_reaction, chat_member, ...) never arrive, so their
        # next_offsets are never marked done by any handler and the
        # persisted offset stalls behind the gap forever — every
        # restart then re-delivers the first message after the gap and
        # duplicates a whole Muse turn. Fill ONLY ids that were never
        # delivered in any poll: an in-flight text turn's update IS in
        # some batch's delivered set, so its offset is never filled
        # early and the contiguous-prefix protection is preserved.
        _delivered_ids = {u.get("update_id") for u in updates.get("result", [])
                          if isinstance(u, dict) and isinstance(u.get("update_id"), int)}
        if _delivered_ids:
            _gap_lo = max(_prev_max_id, int(state.get("offset", 0) or 0))
            _gap_hi = max(_delivered_ids)
            _missing = [m + 1 for m in range(_gap_lo, _gap_hi)
                        if m not in _delivered_ids]
            if _missing:
                log.info("Filling %d never-delivered update offset(s): %s",
                         len(_missing), _missing)
                _mark_offsets_done(state, _missing)
            _prev_max_id = max(_prev_max_id, _gap_hi)

        if _poison_unparsed:
            # An entry arrived with no usable update_id, so it cannot be
            # marked done by id. Advance the persisted offset past the whole
            # batch: every other update in this batch was already handled
            # above. Only runs when a poison entry was actually seen, so
            # in-flight text turns are unaffected in normal batches.
            _max = max((u["update_id"] for u in updates.get("result", [])
                        if isinstance(u, dict)
                        and isinstance(u.get("update_id"), int)), default=None)
            if _max is not None:
                _mark_offsets_done(state, range(int(state.get("offset", 0) or 0) + 1, _max + 2))

        # On-demand: close the Muse browser after MUSE_IDLE_TIMEOUT
        # seconds with no handled message. The browser restarts lazily
        # on the next message (cold start ~4-6 s). The daemon keeps
        # polling Telegram the whole time.
        if _turn_in_flight():
            # A turn is running in the worker thread: the browser is in use,
            # so it is not idle. Refresh the clock instead of closing it.
            last_activity = time.time()
        elif maybe_idle_close(state, last_activity):
            # The browser was just closed for idling. Reset the idle clock
            # so a shim re-warm (e.g. a Mini App read) gets a full idle
            # window before the daemon will close it again — otherwise the
            # daemon can close a freshly-warmed browser mid-read.
            last_activity = time.time()
        write_status(state)


if __name__ == "__main__":
    main()
