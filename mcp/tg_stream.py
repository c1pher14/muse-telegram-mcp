"""Authenticated SSE transport for the Telegram Mini App (tg_stream.py).

Mounted on the shared MCP server (uvicorn, single worker, port 8443) and
dispatched from the same ASGI entry point as tg_panel.py.

STREAMING GRANULARITY: the loopback shim emits CHUNK-level deltas, not
token-level deltas. It polls the DOM roughly every 300 ms behind a
stability gate, so one SSE event here carries a whole chunk of text --
sometimes a few words, sometimes a full line. Never describe this as
token streaming in the UI or in any client copy.

REGISTRY NOTE: the stream registry lives in process memory. That is only
correct because the server runs as a single uvicorn worker; a second
worker would not see another worker's streams and resume would break.

Auth is delegated to tg_secure_form: initData is validated against the
HMAC secret derived from THAT bot's token, never against initDataUnsafe.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from tg_secure_form import (
    _validate_init_data,
    _read_bot_token,
    ALLOWED_USER_ID,
    BASE_DIR,
    SHIM_PORTS,
    canonical_bot,
)

LOGGER = logging.getLogger("tg_stream")

SESSION_TOKEN_DIR = os.environ.get(
    "TG_SESSION_TOKEN_DIR", os.path.join(BASE_DIR, "session-tokens"))
SESSION_TTL_SECONDS = 1800
# SECURITY (fullpass 2026-11-30, F3): absolute session lifetime. The
# sliding TTL above is refreshed on every resolve, so a token in
# continuous use never expired. `minted` is stamped once at mint and
# never rewritten; a token older than this is dead even if active.
# 8h covers a full day of Mini App use; re-auth via initData mints a
# fresh token (app.js already retries once on 403).
SESSION_MAX_AGE_SECONDS = 8 * 3600
STREAM_RETENTION_SECONDS = 900
# _sweep_streams (retention 900s) already drops finished streams, so 50 bounds concurrent/recent streams without accumulating.
MAX_STREAMS = 50
MAX_BUFFER_ENTRIES = 2000
MAX_BUFFER_CHARS = 1_000_000
MAX_PROMPT_CHARS = 20000
MAX_BODY_BYTES = 64 * 1024
SHIM_TIMEOUT_SECONDS = 660
SHIM_MODEL = "muse-spark-1.3"
PING_INTERVAL_SECONDS = 25.0

# Bot slug -> loopback shim port, from the BOTS_JSON registry
# (see tg_secure_form.py; example in mcp/bots.example.json). Bots without
# a shim port are rejected.
# (SHIM_PORTS is imported from tg_secure_form; see the import above.)

TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,200}$")

# perf-r7 lane-server: in-memory session-token cache.
#
# _resolve_session_token used to read + JSON-parse + rewrite the token file
# on EVERY /tg-* request. The cache skips the read/parse/rewrite on the
# hot path, but it must NOT skip the mtime touch: the telegram daemon's
# idle-close (L1) reads the newest session-token mtime as Mini App
# activity, and a token whose mtime stops moving looks idle — the browser
# would be closed under an active Mini App session. So a cache hit still
# does os.utime() (one cheap syscall, no content write) and only rewrites
# the file content at most once per _TOKEN_CACHE_REWRITE_SECONDS, so a
# process restart never sees a `created` more than ~60 s stale. Cache
# validity is judged on the entry's own timestamps (sliding 30-min TTL,
# 8 h absolute cap — same semantics as the file path), and the entry is
# only trusted while the file still exists with exactly the mtime the
# cache last set: any external rewrite/delete (purge, another process)
# changes the mtime and forces a full re-read. Single uvicorn worker, so
# a module-level dict is the whole cache; bounded to _TOKEN_CACHE_MAX
# entries (oldest evicted first).
_TOKEN_CACHE = {}
_TOKEN_CACHE_MAX = 512
_TOKEN_CACHE_REWRITE_SECONDS = 60.0


def _token_cache_store(token, bot, user_id, minted_iso, mtime_ns):
    """Record a resolved token in the cache (bounded, oldest evicted)."""
    now = time.time()
    minted_epoch = None
    if isinstance(minted_iso, str):
        age = _age_seconds(minted_iso)
        if age is not None:
            minted_epoch = now - age
    _TOKEN_CACHE[token] = {
        "bot": bot,
        "user_id": user_id,
        "minted_iso": minted_iso,
        "minted_epoch": minted_epoch,
        "touched": now,
        "written": now,
        "mtime_ns": mtime_ns,
    }
    while len(_TOKEN_CACHE) > _TOKEN_CACHE_MAX:
        _TOKEN_CACHE.pop(next(iter(_TOKEN_CACHE)), None)


def _token_cache_touch(token, entry, path):
    """Refresh a cache entry's activity (utime + timestamps).

    Returns True when the caller may serve the cached (bot, user_id)
    without touching the file content, False when the file content must
    be rewritten first (rewrite interval elapsed) or the entry is dead.
    Never raises: any failure here falls back to the full file path.
    """
    now = time.time()
    if now - entry["touched"] > SESSION_TTL_SECONDS:
        _delete_token_file(path)
        _TOKEN_CACHE.pop(token, None)
        return False
    if entry["minted_epoch"] is not None and now - entry["minted_epoch"] > SESSION_MAX_AGE_SECONDS:
        _delete_token_file(path)
        _TOKEN_CACHE.pop(token, None)
        return False
    entry["touched"] = now
    try:
        ns = time.time_ns()
        os.utime(path, ns=(ns, ns))
        entry["mtime_ns"] = ns
    except OSError:
        pass
    if now - entry["written"] >= _TOKEN_CACHE_REWRITE_SECONDS:
        return False
    return True


def _token_cache_rewrite(token, entry, path):
    """Rewrite a cached token's file content from the cache (no re-read).

    Refreshes `created` to now so the on-disk record keeps tracking
    activity; `minted` is preserved so the 8 h absolute cap is unchanged.
    Returns True on success.
    """
    record = {
        "bot": entry["bot"],
        "user_id": entry["user_id"],
        "created": _utc_now_iso(),
        "minted": entry["minted_iso"],
    }
    try:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(record, handle)
    except OSError:
        return False
    try:
        entry["mtime_ns"] = os.stat(path).st_mtime_ns
    except OSError:
        pass
    entry["written"] = time.time()
    return True

# Title bug (2026-12-01): the Muse sidebar appends a volatile last-active
# relative time to the row text ("Telegram 14h", "Main chat just now",
# "Project Alpha – Tasks 21h"). The driver now strips it, but
# a target persisted while titles were polluted ("Telegram 14h") must
# still match the clean live title ("Telegram") — and vice versa. Same
# rule as cleanThreadTitle in muse-driver.mjs and stripRelativeTimeSuffix
# in tg_miniapp/app.js — keep the three in sync. Bare dates ("Dec 1")
# are deliberately NOT stripped: no evidence the sidebar renders them.
_RELATIVE_TIME_SUFFIX_RE = re.compile(
    r"(?:^|\s+)(?:just now"
    r"|\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes"
    r"|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks"
    r"|mo|mos|month|months|y|yr|yrs|year|years)"
    r"|Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|\d{1,2}:\d{2}\s*(?:[AP]M)?)\s*$",
    re.IGNORECASE,
)


def _strip_relative_time(text):
    """Strip a trailing volatile relative-time token from a thread title.

    Pure. "Telegram 14h" -> "Telegram", "Main chat just now" ->
    "Main chat", "Project Alpha – Tasks 21h" -> the bare name.
    A title that is only a time returns "".
    """
    t = str(text or "")
    for _ in range(3):
        nxt = _RELATIVE_TIME_SUFFIX_RE.sub("", t).strip()
        if nxt == t:
            break
        t = nxt
    return t


def _title_matches(target, title):
    """True when a target names the thread titled `title`.

    Exact match, the driver's substring match (target >= 4 chars), or a
    match after stripping a stale relative-time suffix from both sides —
    so "Telegram 14h" still names "Telegram" and "Telegram" still names
    a (hypothetically re-polluted) "Telegram 14h". Pure, for tests.
    """
    if target is None or title is None:
        return False
    target_s = str(target)
    title_s = str(title)
    if target_s.lower() == title_s.lower():
        return True
    if len(target_s) >= 4 and target_s.lower() in title_s.lower():
        return True
    stripped_target = _strip_relative_time(target_s)
    stripped_title = _strip_relative_time(title_s)
    return bool(stripped_target) and stripped_target.lower() == stripped_title.lower()

# stream_id -> stream record. In-process only; see the module docstring.
STREAMS = {}
STREAMS_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# small pure helpers
# --------------------------------------------------------------------------

def _utc_now_iso():
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _age_seconds(created):
    """Return the age in seconds of an ISO-8601 timestamp, or None if unparsable."""
    if not isinstance(created, str):
        return None
    try:
        stamp = datetime.fromisoformat(created)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _token_prefix(token):
    """Return a log-safe prefix of a token (never the whole value)."""
    if not isinstance(token, str):
        return "?"
    return token[:6]


def _parse_shim_sse_line(line):
    """Parse one shim SSE line into (kind, value).

    kind is one of "delta" (value = content string), "done" (value None),
    "error" (value = message string), "thread" (value = dict with
    "new_thread_url" and optional "new_thread_id") or "ignore" (value None).
    """
    if isinstance(line, (bytes, bytearray)):
        try:
            line = bytes(line).decode("utf-8", "replace")
        except Exception:
            return ("ignore", None)
    if not isinstance(line, str):
        return ("ignore", None)
    text = line.strip()
    if not text.startswith("data:"):
        return ("ignore", None)
    payload = text[5:].strip()
    if not payload:
        return ("ignore", None)
    if payload == "[DONE]":
        return ("done", None)
    try:
        obj = json.loads(payload)
    except ValueError:
        return ("ignore", None)
    if not isinstance(obj, dict):
        return ("ignore", None)
    err = obj.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        if isinstance(msg, str) and msg:
            return ("error", msg)
        return ("error", "shim error")
    if isinstance(err, str) and err:
        return ("error", err)
    phase = obj.get("phase")
    if phase in ("queued", "thinking", "writing"):
        return ("phase", phase)
    info = obj.get("new_thread_url")
    if isinstance(info, str) and info:
        thread = {"new_thread_url": info}
        thread_id = obj.get("new_thread_id")
        if isinstance(thread_id, str) and thread_id:
            thread["new_thread_id"] = thread_id
        return ("thread", thread)
    choices = obj.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            delta = first.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if isinstance(content, str) and content:
                    return ("delta", content)
    return ("ignore", None)


# --------------------------------------------------------------------------
# session token files (same pattern as tg_panel.py)
# --------------------------------------------------------------------------

def _ensure_token_dir():
    """Create the session token directory with 0700 permissions if missing."""
    try:
        os.makedirs(SESSION_TOKEN_DIR, mode=0o700, exist_ok=True)
    except OSError:
        return False
    try:
        os.chmod(SESSION_TOKEN_DIR, 0o700)
    except OSError:
        pass
    return True


def _delete_token_file(path):
    """Best-effort removal of a token file."""
    try:
        os.unlink(path)
    except OSError:
        pass


def _mint_session_token(bot, user_id):
    """Mint a session token file and return the token, or None on failure."""
    if not _ensure_token_dir():
        return None
    record = {"bot": bot, "user_id": user_id, "created": _utc_now_iso(),
              "minted": _utc_now_iso()}
    for _ in range(5):
        token = secrets.token_urlsafe(32)
        if not TOKEN_RE.match(token):
            continue
        path = os.path.join(SESSION_TOKEN_DIR, token + ".json")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        except OSError:
            return None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
        except OSError:
            _delete_token_file(path)
            return None
        try:
            _token_cache_store(
                token, bot, user_id, record["minted"],
                os.stat(path).st_mtime_ns)
        except OSError:
            pass
        return token
    return None


def _resolve_session_token(token):
    """Resolve a session token to (bot, user_id), or (None, None) if invalid.

    Hot path is the in-memory cache (see _TOKEN_CACHE above): a hit whose
    file still carries the mtime the cache last set is served without
    reading the file at all, after a cheap os.utime() that keeps the
    daemon's token-mtime activity signal moving. A miss, an externally
    changed file, or the ~60 s rewrite interval falls through to the
    original file read + rewrite, with the same 30-min sliding TTL and
    8 h absolute cap.
    """
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        return (None, None)
    path = os.path.join(SESSION_TOKEN_DIR, token + ".json")
    entry = _TOKEN_CACHE.get(token)
    if entry is not None:
        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            _TOKEN_CACHE.pop(token, None)
            return (None, None)
        if mtime_ns != entry["mtime_ns"]:
            # Externally rewritten/deleted-and-recreated: do not trust it.
            _TOKEN_CACHE.pop(token, None)
        elif _token_cache_touch(token, entry, path):
            return (entry["bot"], entry["user_id"])
        elif token in _TOKEN_CACHE:
            # Rewrite interval elapsed (entry still alive): refresh the
            # file content from the cache instead of re-reading it.
            if _token_cache_rewrite(token, entry, path):
                return (entry["bot"], entry["user_id"])
            _TOKEN_CACHE.pop(token, None)
        else:
            return (None, None)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            record = json.load(handle)
    except (OSError, ValueError):
        return (None, None)
    if not isinstance(record, dict):
        _delete_token_file(path)
        return (None, None)
    bot = record.get("bot")
    user_id = record.get("user_id")
    if not isinstance(bot, str) or not isinstance(user_id, int):
        _delete_token_file(path)
        return (None, None)
    age = _age_seconds(record.get("created"))
    if age is None or age > SESSION_TTL_SECONDS:
        _delete_token_file(path)
        return (None, None)
    # Absolute cap (F3): `minted` is stamped once at mint. Tokens minted
    # before this fix have no `minted` key; stamp one on first resolve so
    # they get at most SESSION_MAX_AGE_SECONDS more, then die. The sliding
    # `created` rewrite below is intentionally kept: daemon idle-close L1
    # reads token-file recency as activity, and must keep seeing it.
    minted_age = _age_seconds(record.get("minted"))
    if minted_age is None:
        record["minted"] = _utc_now_iso()
        minted_age = 0
    if minted_age > SESSION_MAX_AGE_SECONDS:
        _delete_token_file(path)
        return (None, None)
    try:
        record["created"] = _utc_now_iso()
        with open(path, "w") as f:
            json.dump(record, f)
    except Exception:
        pass
    try:
        _token_cache_store(
            token, bot, user_id, record.get("minted"),
            os.stat(path).st_mtime_ns)
    except OSError:
        pass
    return (bot, user_id)


# --------------------------------------------------------------------------
# stream registry
# --------------------------------------------------------------------------

_VISIBILITY = {}
_VISIBILITY_LOCK = threading.Lock()


def set_visibility(bot, user_id, visible):
    with _VISIBILITY_LOCK:
        _VISIBILITY[(bot, user_id)] = (bool(visible), time.time())


def _is_visibly_watching(bot, user_id, max_age_s=20.0):
    with _VISIBILITY_LOCK:
        rec = _VISIBILITY.get((bot, user_id))
    return bool(rec and rec[0] and (time.time() - rec[1]) <= max_age_s)


def _set_phase(stream, phase):
    with stream["lock"]:
        stream["phase"] = phase


def _notify_reply_ready(stream):
    """Bot DM ping when a Mini App reply lands.

    Mini App replies never touch the Telegram chat, so Telegram has
    nothing to notify about when the app is backgrounded. One ping per
    stream (dedup flag), notification explicitly enabled, short text
    with no reply content. TG_NOTIFY_ON_DONE=0 disables. Never raises.
    """
    if os.environ.get("TG_NOTIFY_ON_DONE", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return False
    with stream["lock"]:
        if stream.get("notified") or stream.get("notify_inflight"):
            return False
        stream["notify_inflight"] = True
        bot = stream.get("bot")
        user_id = stream.get("user_id") or ALLOWED_USER_ID
        failed = bool(stream.get("error"))
    # Visibility-aware: if the Mini App is open and heartbeating, the
    # reply is already on screen — a Telegram ping would be noise.
    if _is_visibly_watching(bot, user_id):
        with stream["lock"]:
            stream["notify_inflight"] = False
            stream["notified"] = True
            stream["notify_suppressed_visible"] = True
        return False
    try:
        token = _read_bot_token(bot)
        if not token or not user_id:
            with stream["lock"]:
                stream["notify_inflight"] = False
            return False
        _msg = {
            "chat_id": user_id,
            "text": ("Reply failed in the Mini App." if failed
                     else "Reply ready in the Mini App."),
            "disable_notification": False,
        }
        _base = os.environ.get("MINIAPP_BASE_URL", "").strip()
        if _base:
            _sep = "&" if "?" in _base else "?"
            _msg["reply_markup"] = {"inline_keyboard": [[
                {"text": "Open chat",
                 "web_app": {"url": "%s%sbot=%s" % (_base, _sep, bot)}}]]}
        payload = json.dumps(_msg).encode("utf-8")
        req = urllib.request.Request(
            "https://api.telegram.org/bot%s/sendMessage" % token,
            data=payload,
            headers={"content-type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read().decode("utf-8", "replace")
            ok = resp.status == 200
            try:
                ok = ok and json.loads(body).get("ok") is True
            except Exception:
                ok = False
        with stream["lock"]:
            stream["notify_inflight"] = False
            if ok:
                stream["notified"] = True
        return ok
    except Exception:
        with stream["lock"]:
            stream["notify_inflight"] = False
        LOGGER.warning("reply-ready notify failed bot=%s", bot)
        return False


def _finish_stream(stream, error=None):
    """Mark a stream finished (optionally with an error) and wake subscribers."""
    first_finish = False
    with stream["lock"]:
        if error and not stream["error"]:
            stream["error"] = error
        if not stream["done"]:
            first_finish = True
        stream["done"] = True
        stream["phase"] = "error" if stream.get("error") else "done"
        if stream["finished_at"] is None:
            stream["finished_at"] = time.time()
    if first_finish:
        threading.Thread(target=_notify_reply_ready, args=(stream,),
                         daemon=True).start()


def _append_delta(stream, text):
    """Append one chunk-level delta under the lock, applying backpressure.

    Returns False when the stream is already finished. If the buffer caps
    would be exceeded the caller sleeps and retries rather than dropping a
    delta, so resume never silently loses text.
    """
    while True:
        with stream["lock"]:
            if stream["done"] or stream["error"]:
                return False
            if (len(stream["buffer"]) < MAX_BUFFER_ENTRIES
                    and stream["chars"] + len(text) <= MAX_BUFFER_CHARS):
                stream["seq"] += 1
                stream["phase"] = "writing"
                stream["buffer"].append({"seq": stream["seq"], "content": text})
                stream["chars"] += len(text)
                return True
        time.sleep(0.1)


def _sweep_streams():
    """Drop finished streams older than the retention window."""
    now = time.time()
    with STREAMS_LOCK:
        for stream_id in list(STREAMS.keys()):
            record = STREAMS.get(stream_id)
            if record is None:
                continue
            finished_at = record.get("finished_at")
            if finished_at is not None and now - finished_at > STREAM_RETENTION_SECONDS:
                STREAMS.pop(stream_id, None)


def _get_stream(stream_id):
    """Look up a live stream record by id, or None."""
    if not isinstance(stream_id, str) or not stream_id:
        return None
    with STREAMS_LOCK:
        return STREAMS.get(stream_id)


def _chat_exists(bot, chat):
    """True if `chat` names a thread in this bot's browser (url, id, or title); False if it names nothing; None if the check could not be performed (shim error/timeout). Never raises.

    Title matching is substring, case-insensitive — the same match the
    driver uses to open a chat. The sidebar title carries a volatile
    relative timestamp (e.g. "Main chat just now"), so an exact match
    rejects a real thread. A thread URL is also matched by its bare
    UUID, since the shim's rows often carry no url/id, only a title.
    M5: a short substring matches almost any title ("a" is in every
    title), so substring matching requires a target of at least 4
    characters; an exact title match of any length still counts.
    Title bug (2026-12-01): the volatile timestamp ALSO breaks the
    reverse direction — a target persisted WITH a stale suffix
    ("Telegram 14h") against a live title WITHOUT it ("Telegram").
    _title_matches covers both directions by stripping the suffix.
    """
    port = SHIM_PORTS.get(bot)
    if not port:
        return None
    url = "http://127.0.0.1:%s/v1/muse/chats" % (port,)
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        chats = data["chats"]
        target = str(chat)
        candidates = {target}
        m = re.search(r"/thread/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", target, re.I)
        if m:
            candidates.add(m.group(1))
        for entry in chats:
            if not isinstance(entry, dict):
                continue
            for key in ("url", "id"):
                value = entry.get(key)
                if value is not None and str(value) in candidates:
                    return True
            if _title_matches(target, entry.get("title")):
                return True
        return False
    except Exception as exc:
        LOGGER.warning("chat check failed for bot %s: %s", bot, exc)
        return None


def _find_active_stream(bot, user_id):
    """Return the id of a still-running stream for this bot and user, or None."""
    with STREAMS_LOCK:
        for stream_id, record in STREAMS.items():
            if record.get("bot") != bot:
                continue
            if record.get("user_id") != user_id:
                continue
            if not record.get("done") and not record.get("error"):
                return stream_id
    return None


def _register_stream(stream_id, bot, user_id, chat=None):
    """Create and register a stream record; returns the record or None if full.

    M7: the MAX_STREAMS cap counts only still-running streams. Finished
    records are retained for status/resume until the 900 s sweep, but
    counting them toward the cap 503'd new turns after ~50 turns in
    15 minutes even though nothing was running.
    """
    with STREAMS_LOCK:
        # M7 (review): counting only active streams must not unbind the
        # dict — finished records linger until the 900 s sweep, so evict
        # the oldest finished records once the registry grows past
        # 2x the active cap. A stream that died without done/error still
        # counts as active (the producer finishes on every exit path),
        # so the active cap below still bounds concurrent turns.
        if len(STREAMS) >= MAX_STREAMS * 2:
            finished = sorted(
                (sid for sid, r in STREAMS.items()
                 if r is not None and (r.get("done") or r.get("error"))),
                key=lambda sid: STREAMS[sid].get("finished_at") or 0,
            )
            for sid in finished:
                if len(STREAMS) < MAX_STREAMS * 2:
                    break
                STREAMS.pop(sid, None)
        active = sum(
            1 for r in STREAMS.values()
            if r is not None and not r.get("done") and not r.get("error")
        )
        if active >= MAX_STREAMS:
            return None
        record = {
            "bot": bot,
            "user_id": user_id,
            "buffer": [],
            "seq": 0,
            "chars": 0,
            "done": False,
            "error": None,
            "created": time.time(),
            "finished_at": None,
            "lock": threading.Lock(),
            "chat": chat if isinstance(chat, str) or (isinstance(chat, int) and not isinstance(chat, bool)) else None,
            "phase": "queued",
            "new_thread_url": None,
            "new_thread_id": None,
        }
        STREAMS[stream_id] = record
        return record


# --------------------------------------------------------------------------
# producer thread
# --------------------------------------------------------------------------

def _producer_thread(stream, prompt, chat, new_thread):
    """Run one blocking shim turn and feed chunk-level deltas into the buffer."""
    bot = stream["bot"]
    port = SHIM_PORTS.get(bot)
    if port is None:
        _finish_stream(stream, error="unknown bot")
        return
    url = "http://127.0.0.1:%d/v1/chat/completions" % port
    body = {
        "model": SHIM_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
    }
    if chat is not None:
        body["chat"] = chat
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream",
    }
    if new_thread:
        headers["x-muse-thread"] = "new"
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    # Honest phase: queued until shim reports turn actually started
    # (turn lock acquired); never claim thinking while queued.
    _set_phase(stream, "queued")
    LOGGER.info("stream start bot=%s port=%d", bot, port)
    try:
        with urllib.request.urlopen(request, timeout=SHIM_TIMEOUT_SECONDS) as response:
            for raw_line in response:
                kind, value = _parse_shim_sse_line(raw_line)
                if kind == "delta":
                    if not _append_delta(stream, value):
                        break
                elif kind == "phase":
                    _set_phase(stream, value)
                elif kind == "error":
                    _finish_stream(stream, error=value)
                    LOGGER.warning("stream shim error bot=%s", bot)
                    return
                elif kind == "thread":
                    with stream["lock"]:
                        stream["new_thread_url"] = value.get("new_thread_url")
                        if value.get("new_thread_id"):
                            stream["new_thread_id"] = value["new_thread_id"]
                elif kind == "done":
                    break
    except urllib.error.HTTPError as exc:
        _finish_stream(stream, error="shim http error %s" % exc.code)
        LOGGER.warning("stream http error bot=%s code=%s", bot, exc.code)
        return
    except (urllib.error.URLError, OSError, ValueError):
        _finish_stream(stream, error="shim connection failed")
        LOGGER.warning("stream network error bot=%s", bot)
        return
    _finish_stream(stream)
    LOGGER.info("stream done bot=%s seq=%d", bot, stream["seq"])


# --------------------------------------------------------------------------
# ASGI plumbing
# --------------------------------------------------------------------------

def _json_headers(length):
    """Headers for a JSON error/status response."""
    return [
        (b"content-type", b"application/json"),
        (b"cache-control", b"no-store"),
        (b"content-length", str(length).encode("ascii")),
    ]


def _sse_headers():
    """Headers for an SSE response."""
    return [
        (b"content-type", b"text/event-stream"),
        (b"cache-control", b"no-store"),
        (b"connection", b"keep-alive"),
        (b"x-accel-buffering", b"no"),
    ]


async def _send_json(send, status, payload):
    """Send a complete JSON response."""
    body = json.dumps(payload).encode("utf-8")
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": _json_headers(len(body)),
    })
    await send({"type": "http.response.body", "body": body})


async def _send_error(send, status, message):
    """Send a JSON error response with no-store caching."""
    await _send_json(send, status, {"status": "error", "message": message})


def _sse_event(payload):
    """Encode one SSE data frame."""
    return b"data: " + json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n\n"


async def _read_body(receive, limit):
    """Read the full request body, or return None if it exceeds the limit."""
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return None
        if message.get("type") != "http.request":
            continue
        chunk = message.get("body", b"") or b""
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


async def _read_json_body(receive, send):
    """Read and decode a JSON object body; sends the error itself and returns None."""
    raw = await _read_body(receive, MAX_BODY_BYTES)
    if raw is None:
        await _send_error(send, 413, "body too large")
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        await _send_error(send, 400, "invalid json")
        return None
    if not isinstance(data, dict):
        await _send_error(send, 400, "invalid json")
        return None
    return data


# --------------------------------------------------------------------------
# route: POST /tg-session
# --------------------------------------------------------------------------

async def _handle_session_post(scope, receive, send):
    """Validate initData for a bot and mint a 30-minute session token."""
    data = await _read_json_body(receive, send)
    if data is None:
        return
    init_data = data.get("initData")
    bot_raw = data.get("bot")
    if not isinstance(init_data, str) or not init_data:
        await _send_error(send, 400, "missing initData")
        return
    if not isinstance(bot_raw, str) or not bot_raw:
        await _send_error(send, 400, "missing bot")
        return
    try:
        bot = canonical_bot(bot_raw)
    except Exception:
        bot = None
    if not bot or bot not in SHIM_PORTS:
        await _send_error(send, 403, "unknown bot")
        return
    try:
        bot_token = _read_bot_token(bot)
    except Exception:
        bot_token = None
    if not bot_token:
        await _send_error(send, 403, "bot token unavailable")
        return
    try:
        ok, user_id, _err = _validate_init_data(init_data, bot_token)
    except Exception:
        ok, user_id = False, None
    if not ok or user_id != ALLOWED_USER_ID:
        await _send_error(send, 403, "invalid initData")
        return
    token = _mint_session_token(bot, user_id)
    if token is None:
        await _send_error(send, 500, "token mint failed")
        return
    LOGGER.info("session minted bot=%s token=%s...", bot, _token_prefix(token))
    await _send_json(send, 200, {
        "status": "ok",
        "token": token,
        "bot": bot,
        "expires_in": SESSION_TTL_SECONDS,
    })


# --------------------------------------------------------------------------
# route: POST /tg-stream-start
# --------------------------------------------------------------------------

async def _handle_stream_start_post(scope, receive, send):
    """Start one shim turn for a bot and return its stream id."""
    data = await _read_json_body(receive, send)
    if data is None:
        return
    token = data.get("token")
    prompt = data.get("prompt")
    chat = data.get("chat")
    new_thread = data.get("new_thread", False)

    bot, user_id = _resolve_session_token(token)
    if bot is None:
        await _send_error(send, 403, "invalid session")
        return
    if bot not in SHIM_PORTS:
        await _send_error(send, 403, "unknown bot")
        return
    if not isinstance(prompt, str) or not prompt.strip():
        await _send_error(send, 400, "missing prompt")
        return
    if len(prompt) > MAX_PROMPT_CHARS:
        await _send_error(send, 400, "prompt too long")
        return
    if chat is not None:
        if isinstance(chat, bool) or not isinstance(chat, (str, int)):
            await _send_error(send, 400, "invalid chat")
            return
        if isinstance(chat, str) and chat.isdigit():
            await _send_error(send, 400, "invalid chat")
            return
        exists = await asyncio.to_thread(_chat_exists, bot, chat)
        if exists is False:
            await _send_error(send, 400, "unknown chat")
            return
        if exists is None:
            LOGGER.warning("chat check could not be performed for bot %s chat %r; refusing", bot, chat)
            await _send_error(send, 503, "could not verify chat")
            return
    if new_thread is None:
        new_thread = False
    if not isinstance(new_thread, bool):
        await _send_error(send, 400, "invalid new_thread")
        return

    _sweep_streams()

    existing = _find_active_stream(bot, user_id)
    if existing is not None:
        await _send_json(send, 409, {
            "status": "error",
            "message": "turn in progress",
            "stream_id": existing,
        })
        return

    stream_id = secrets.token_urlsafe(16)
    stream = _register_stream(stream_id, bot, user_id, chat=chat)
    if stream is None:
        await _send_error(send, 503, "too many streams")
        return

    worker = threading.Thread(
        target=_producer_thread,
        args=(stream, prompt, chat, new_thread),
        daemon=True,
    )
    worker.start()
    LOGGER.info("stream registered bot=%s stream=%s", bot, stream_id)
    await _send_json(send, 200, {"status": "ok", "stream_id": stream_id})


# --------------------------------------------------------------------------
# route: GET /tg-stream
# --------------------------------------------------------------------------

async def _handle_stream_get(scope, receive, send, query):
    """Subscribe to a stream over SSE, replaying buffered entries after last_seq."""
    token = (query.get("token") or [""])[0]
    stream_id = (query.get("stream_id") or [""])[0]
    last_seq_raw = (query.get("last_seq") or ["0"])[0]

    bot, user_id = _resolve_session_token(token)
    if bot is None:
        await _send_error(send, 403, "invalid session")
        return
    try:
        last_seq = int(last_seq_raw)
    except (TypeError, ValueError):
        await _send_error(send, 400, "invalid last_seq")
        return
    if last_seq < 0:
        await _send_error(send, 400, "invalid last_seq")
        return

    stream = _get_stream(stream_id)
    if stream is None:
        await _send_error(send, 410, "stream gone")
        return
    if stream["bot"] != bot:
        await _send_error(send, 403, "wrong bot for stream")
        return
    # M5: streams are scoped per session/user, not per bot — a session for
    # the same bot but a different user must not subscribe to this stream.
    # A missing user on either side never matches (None == None must not
    # authorize).
    if user_id is None or stream.get("user_id") is None or stream.get("user_id") != user_id:
        await _send_error(send, 403, "wrong user for stream")
        return

    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": _sse_headers(),
    })

    disconnected = False

    async def _watch_disconnect():
        nonlocal disconnected
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
                return

    watcher = asyncio.ensure_future(_watch_disconnect())
    cursor = last_seq
    # Poll, don't wait on an event: the producer thread runs outside the
    # event loop, and an event bound to the loop that started the stream
    # goes silent if that loop ever closes (a second asyncio.run, a
    # restart). Chunk-level deltas arrive >=300ms apart, so a 0.2s poll
    # costs nothing and cannot lose a wakeup.
    last_send = time.monotonic()
    try:
        while not disconnected:
            with stream["lock"]:
                pending = [entry for entry in stream["buffer"] if entry["seq"] > cursor]
                done = stream["done"]
                error = stream["error"]
                seq_now = stream["seq"]
                new_thread_url = stream.get("new_thread_url")
                new_thread_id = stream.get("new_thread_id")

            for entry in pending:
                if disconnected:
                    break
                await send({
                    "type": "http.response.body",
                    "body": _sse_event({"seq": entry["seq"], "content": entry["content"]}),
                    "more_body": True,
                })
                cursor = entry["seq"]
                last_send = time.monotonic()

            if disconnected:
                break

            if done and not pending:
                if error:
                    # An error ends the stream INSTEAD of a done frame:
                    # no done event and no [DONE] after it.
                    await send({
                        "type": "http.response.body",
                        "body": _sse_event({"seq": seq_now, "error": error}),
                        "more_body": True,
                    })
                else:
                    done_payload = {"seq": seq_now, "done": True}
                    if new_thread_url:
                        done_payload["new_thread_url"] = new_thread_url
                        if new_thread_id:
                            done_payload["new_thread_id"] = new_thread_id
                    await send({
                        "type": "http.response.body",
                        "body": _sse_event(done_payload),
                        "more_body": True,
                    })
                    await send({
                        "type": "http.response.body",
                        "body": b"data: [DONE]\n\n",
                        "more_body": True,
                    })
                break

            if time.monotonic() - last_send >= PING_INTERVAL_SECONDS:
                if disconnected:
                    break
                await send({
                    "type": "http.response.body",
                    "body": b": ping\n\n",
                    "more_body": True,
                })
                last_send = time.monotonic()
            else:
                await asyncio.sleep(0.2)
    finally:
        watcher.cancel()

    if not disconnected:
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    LOGGER.info("stream subscriber left stream=%s seq=%d", stream_id, cursor)


# --------------------------------------------------------------------------
# ASGI entry point
# --------------------------------------------------------------------------

async def handle_tg_stream(scope, receive, send):
    """Answer tg_stream routes; return True if handled, False if not ours."""
    if scope.get("type") != "http":
        return False
    path = scope.get("path") or ""
    if path not in ("/tg-session", "/tg-stream-start", "/tg-stream"):
        return False

    method = (scope.get("method") or "").upper()

    if path == "/tg-session":
        if method != "POST":
            await _send_error(send, 405, "method not allowed")
            return True
        await _handle_session_post(scope, receive, send)
        return True

    if path == "/tg-stream-start":
        if method != "POST":
            await _send_error(send, 405, "method not allowed")
            return True
        await _handle_stream_start_post(scope, receive, send)
        return True

    if method != "GET":
        await _send_error(send, 405, "method not allowed")
        return True
    raw_query = scope.get("query_string") or b""
    try:
        query = urllib.parse.parse_qs(raw_query.decode("latin-1"), keep_blank_values=True)
    except Exception:
        query = {}
    await _handle_stream_get(scope, receive, send, query)
    return True
