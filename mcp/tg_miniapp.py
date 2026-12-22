"""ASGI handler for the Telegram Mini App front end.

Serves the static Mini App bundle (index.html / app.js / app.css) out of
APP_DIR, proxies chat, media, and approval reads to the per-bot loopback shim,
exposes stream status from tg_stream, lists pending credential requests,
decides approvals, submits credentials, and hands out downloaded files from
DOWNLOADS_DIR.  Every dynamic route is gated by a session token resolved via
tg_stream._resolve_session_token; token values are never written to logs.

Entry point: handle_tg_miniapp(scope, receive, send) -> bool
    True  -> this module answered the request
    False -> foreign path, caller should keep routing
"""

from __future__ import annotations

import asyncio
import contextvars
import gzip
import threading
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from tg_approve_form import DECISIONS, _write_status
from tg_panel import _read_approval, _decide, _nobutton_text
from tg_secure_form import (
    ALLOWED_USER_ID,
    BOTS,
    _now,
    _read_bot_token,
    _validate_init_data,
    canonical_bot,
    find_pending_request_token,
    list_pending_requests,
    submit_credential,
)
import shim_decide
from tg_stream import SHIM_PORTS, _find_active_stream, _get_stream, _resolve_session_token
try:
    from tg_stream import set_visibility
except ImportError:  # older tg_stream without visibility registry
    def set_visibility(bot, user_id, visible):
        pass

# Static bundle lives next to this module by default; override with
# TG_MINIAPP_DIR. Downloads default to ./downloads; override with
# TG_DOWNLOADS_DIR. Neither defaults to a fixed home directory.
APP_DIR = os.environ.get(
    "TG_MINIAPP_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_miniapp"))
DOWNLOADS_DIR = os.environ.get("TG_DOWNLOADS_DIR", "./downloads")

PROXY_TIMEOUT = 60.0
_REQ_HEADERS = contextvars.ContextVar("tg_miniapp_headers", default=())

_STATIC_ROUTES = ("/tg-app", "/tg-app/app.js", "/tg-app/app.css", "/tg-app/bots.json")
_JSON_ROUTES = (
    "/tg-chats",
    "/tg-chat",
    "/tg-media",
    "/tg-media-file",
    "/tg-attachment",
    "/tg-stream-status",
    "/tg-stream-active",
    "/tg-approvals",
    "/tg-approvals-decide",
    "/tg-secure-requests",
    "/tg-secure-submit-app",
    "/tg-visibility",
)

OWN_PATHS = tuple(_STATIC_ROUTES) + tuple(_JSON_ROUTES) + (
    "/tg-voice-transcribe", "/tg-speak", "/tg-upload")

_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}

_DEFAULT_CONTENT_TYPE = "application/octet-stream"


# --------------------------------------------------------------------------
# logging
# --------------------------------------------------------------------------

def _log(message):
    """Write a short diagnostic line to stderr. Never pass a token here."""
    try:
        sys.stderr.write("[tg_miniapp] %s\n" % (message,))
        sys.stderr.flush()
    except Exception:
        pass


# --------------------------------------------------------------------------
# endpoint timing instrumentation (phone-proof perf round)
# Per (endpoint, cache_state) ring of server-side ms; every request logs
# one line, and _timing_summary() exposes p50/p95 for tests/diagnostics.
# Cache states: fresh | stale | miss | live | n/a. Driver queue wait is
# inside the live fetch ms (the shim serial queue); cache hits bypass it.
# --------------------------------------------------------------------------

_TIMINGS = {}
_TIMINGS_MAX = 200


def _record_timing(endpoint, cache_state, ms):
    key = (endpoint, cache_state)
    ring = _TIMINGS.setdefault(key, [])
    ring.append(float(ms))
    if len(ring) > _TIMINGS_MAX:
        del ring[: len(ring) - _TIMINGS_MAX]
    _log("timing endpoint=%s cache=%s ms=%.1f" % (endpoint, cache_state, ms))


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    import math as _math
    idx = min(len(ordered) - 1, max(0, _math.ceil(pct / 100.0 * len(ordered)) - 1))
    return ordered[idx]


def _timing_summary():
    out = {}
    for (endpoint, cache_state), ring in _TIMINGS.items():
        out["%s:%s" % (endpoint, cache_state)] = {
            "n": len(ring),
            "p50_ms": _percentile(ring, 50),
            "p95_ms": _percentile(ring, 95),
        }
    return out


# Hosts embedding this handler must route EVERY path below to it before
# any Bearer middleware, or the route 401s (live bug: /tg-stream-active
# and /tg-visibility were missing from the host allowlist).
# --------------------------------------------------------------------------
# pure helpers (exported for tests)
# --------------------------------------------------------------------------

def _is_valid_bot(bot):
    """True when bot canonicalises to a slug that has a shim port."""
    if not bot or not isinstance(bot, str):
        return False
    try:
        slug = canonical_bot(bot)
    except Exception:
        return False
    if not slug:
        return False
    return slug in SHIM_PORTS


def _proxy_url(bot, shim_path, params):
    """Build the loopback shim URL, or None when the bot is not routable."""
    if not _is_valid_bot(bot):
        return None
    slug = canonical_bot(bot)
    port = SHIM_PORTS.get(slug)
    if not port:
        return None
    clean = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        text = str(value)
        if text == "":
            continue
        clean[key] = text
    url = "http://127.0.0.1:%d%s" % (int(port), shim_path)
    if clean:
        url = url + "?" + urllib.parse.urlencode(clean)
    return url


def _safe_media_path(name):
    """Resolve a download name to an absolute path inside DOWNLOADS_DIR."""
    if not name or not isinstance(name, str):
        return None
    if "/" in name or "\\" in name:
        return None
    if name in (".", ".."):
        return None
    if "\x00" in name:
        return None
    try:
        base = os.path.realpath(DOWNLOADS_DIR)
        candidate = os.path.realpath(os.path.join(base, name))
    except Exception:
        return None
    if candidate == base:
        return None
    try:
        if os.path.commonpath([base, candidate]) != base:
            return None
    except ValueError:
        return None
    return candidate


def _content_type_for(name):
    """Map a filename extension to a response content type."""
    ext = os.path.splitext(name or "")[1].lower()
    return _CONTENT_TYPES.get(ext, _DEFAULT_CONTENT_TYPE)


# --------------------------------------------------------------------------
# internal helpers
# --------------------------------------------------------------------------

def _is_own_path(path):
    if not path:
        return False
    if path in _JSON_ROUTES:
        return True
    if path == "/tg-app" or path.startswith("/tg-app/"):
        return True
    return False


def _first(qs, key):
    values = qs.get(key)
    if not values:
        return None
    return values[0]


def _session_bot(token):
    if not token:
        return None
    try:
        bot, _user_id = _resolve_session_token(token)
    except Exception:
        return None
    return bot


def _session_user(token):
    if not token:
        return None
    try:
        _bot, user_id = _resolve_session_token(token)
    except Exception:
        return None
    return user_id


def _same_bot(left, right):
    if not left or not right:
        return False
    try:
        a = canonical_bot(left)
        b = canonical_bot(right)
    except Exception:
        a = b = None
    if a and b:
        return a == b
    return left == right


def _read_file(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _fetch(url):
    """Blocking GET against the loopback shim; returns (status, body)."""
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=PROXY_TIMEOUT) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), exc.read()
        finally:
            try:
                exc.close()
            except Exception:
                pass


def _error(message):
    return {"status": "error", "message": message}


# --------------------------------------------------------------------------
# ASGI send helpers
# --------------------------------------------------------------------------

async def _send_bytes(send, status, body, content_type, extra_headers=None, head_only=False, cache_control="no-store"):
    headers = [
        (b"content-type", content_type.encode("latin-1")),
        (b"cache-control", cache_control.encode("latin-1")),
        (b"content-length", str(len(body)).encode("latin-1")),
    ]
    for key, value in (extra_headers or ()):
        headers.append((key, value))
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


# --------------------------------------------------------------------------
# perf-r7 lane-server: static-file cache (gzip + ETag + immutable caching)
#
# BEFORE (BASELINE.md): app.js (210 KB) and app.css (43 KB) were served
# uncompressed with `cache-control: no-store` and no ETag, so every Mini
# App open re-downloaded ~253 KB. Now versioned statics (?v=...) are
# served gzip-compressed (brotli is not installed on the VM) with a
# content ETag and `public, max-age=31536000, immutable`; a version bump
# changes the URL, so the cache can never serve a stale bundle. An
# unversioned static still gets an ETag and a short 1 h max-age, and
# If-None-Match answers 304. index.html keeps no-store (it carries the
# version query, so it must always be fresh). JSON/dynamic routes are
# untouched: _send_json/_send_json_raw still send no-store.
# Entries are keyed by filename and invalidated when the file's
# (mtime_ns, size) changes, so a deploy is picked up without a restart.
# --------------------------------------------------------------------------

_STATIC_CACHE = {}
_STATIC_MAX_AGE_VERSIONED = 31536000
_STATIC_MAX_AGE_UNVERSIONED = 3600


def _static_entry(filename):
    """(data, gzipped, etag) for a static file, cached by (mtime, size)."""
    full_path = os.path.join(APP_DIR, filename)
    try:
        stat = os.stat(full_path)
    except OSError:
        return None
    key = (filename, stat.st_mtime_ns, stat.st_size)
    entry = _STATIC_CACHE.get(filename)
    if entry is not None and entry[0] == key:
        return entry[1]
    data = _read_file(full_path)
    if data is None:
        return None
    etag = '"%s"' % (hashlib.sha256(data).hexdigest(),)
    try:
        gzipped = gzip.compress(data, compresslevel=6)
    except Exception:
        gzipped = None
    # Bound the cache to the files this module serves; stale keys for a
    # filename are replaced, never accumulated.
    _STATIC_CACHE[filename] = (key, (data, gzipped, etag))
    return (data, gzipped, etag)


def _client_accepts_gzip(headers):
    for name, value in (headers or ()):
        if name.lower() == b"accept-encoding" and b"gzip" in value.lower():
            return True
    return False


def _header_value(headers, wanted):
    for name, value in (headers or ()):
        if name.lower() == wanted.lower().encode("latin-1"):
            try:
                return value.decode("latin-1")
            except Exception:
                return ""
    return None


def _gzip_if_accepted(body):
    """(body, extra_headers): gzip JSON >1KB when the client accepts it.

    Vary is always sent so a shared cache can never hand gzipped bytes
    to a non-gzip client. gzip;q=0 means identity.
    """
    accept = (_header_value(_REQ_HEADERS.get(), "accept-encoding") or "").lower()
    wants = False
    for part in accept.split(","):
        part = part.strip()
        if part == "gzip" or part.startswith("gzip;"):
            wants = "q=0" not in part.replace(" ", "")
    if wants and len(body) > 1024:
        try:
            return gzip.compress(body, compresslevel=6), [
                (b"content-encoding", b"gzip"), (b"vary", b"Accept-Encoding")]
        except Exception:
            pass
    return body, [(b"vary", b"Accept-Encoding")]


async def _send_json(send, status, payload, head_only=False):
    body, extra = _gzip_if_accepted(json.dumps(payload).encode("utf-8"))
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"pragma", b"no-cache"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ] + extra
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


async def _send_json_raw(send, status, body, head_only=False):
    body, extra = _gzip_if_accepted(body)
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"cache-control", b"no-store"),
        (b"pragma", b"no-cache"),
        (b"content-length", str(len(body)).encode("latin-1")),
    ] + extra
    await send({"type": "http.response.start", "status": int(status), "headers": headers})
    await send({
        "type": "http.response.body",
        "body": b"" if head_only else body,
        "more_body": False,
    })


async def _send_text(send, status, text, head_only=False):
    body = text.encode("utf-8")
    await _send_bytes(send, status, body, "text/plain; charset=utf-8", head_only=head_only)


async def _read_json_body(receive, send):
    chunks = []
    total = 0
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            break
        chunk = message.get("body") or b""
        total += len(chunk)
        if total > 64 * 1024:
            await _send_json(send, 413, _error("body too large"))
            return None
        if chunk:
            chunks.append(chunk)
        if not message.get("more_body", False):
            break
    raw = b"".join(chunks)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        await _send_json(send, 400, _error("invalid json"))
        return None
    if not isinstance(data, dict):
        await _send_json(send, 400, _error("invalid json"))
        return None
    return data


# --------------------------------------------------------------------------
# route handlers
# --------------------------------------------------------------------------

async def _serve_static(path, qs, send, head_only, headers=None):
    if path == "/tg-app/bots.json":
        # Bot display names for the Mini App, from the server-side
        # BOTS_JSON registry (single source of truth; see
        # tg_secure_form.py and mcp/bots.example.json). No auth: slugs and
        # display names are not secrets.
        payload = {"bots": {
            slug: {"display_name": (entry.get("display_name") or slug)}
            for slug, entry in BOTS.items()}}
        await _send_json(send, 200, payload, head_only=head_only)
        return
    if path == "/tg-app":
        bot = _first(qs, "bot")
        if not _is_valid_bot(bot):
            _log("static index rejected: unknown bot")
            await _send_text(send, 403, "unknown bot", head_only=head_only)
            return
        filename = "index.html"
        content_type = "text/html; charset=utf-8"
    elif path == "/tg-app/app.js":
        filename = "app.js"
        content_type = "text/javascript; charset=utf-8"
    elif path == "/tg-app/app.css":
        filename = "app.css"
        content_type = "text/css; charset=utf-8"
    else:
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return

    if filename == "index.html":
        # The index carries the ?v= bundle version: always fresh.
        data = await asyncio.to_thread(_read_file, os.path.join(APP_DIR, filename))
        if data is None:
            _log("static file missing: %s" % (filename,))
            await _send_json(send, 500, _error("static file missing"), head_only=head_only)
            return
        await _send_bytes(send, 200, data, content_type, head_only=head_only)
        return

    entry = await asyncio.to_thread(_static_entry, filename)
    if entry is None:
        _log("static file missing: %s" % (filename,))
        await _send_json(send, 500, _error("static file missing"), head_only=head_only)
        return
    data, gzipped, etag = entry
    versioned = _first(qs, "v") not in (None, "")
    cache_control = (
        "public, max-age=%d, immutable" % (_STATIC_MAX_AGE_VERSIONED,)
        if versioned
        else "public, max-age=%d, must-revalidate" % (_STATIC_MAX_AGE_UNVERSIONED,)
    )
    extra = [(b"etag", etag.encode("latin-1")), (b"vary", b"Accept-Encoding")]
    if _header_value(headers, "if-none-match") == etag:
        await _send_bytes(
            send, 304, b"", content_type,
            extra_headers=extra, head_only=head_only,
            cache_control=cache_control)
        return
    if gzipped is not None and _client_accepts_gzip(headers):
        extra = extra + [(b"content-encoding", b"gzip")]
        await _send_bytes(
            send, 200, gzipped, content_type,
            extra_headers=extra, head_only=head_only,
            cache_control=cache_control)
        return
    await _send_bytes(
        send, 200, data, content_type,
        extra_headers=extra, head_only=head_only,
        cache_control=cache_control)


async def _proxy(send, bot, shim_path, params, head_only, chats_mode=False):
    """Proxy a GET to the loopback shim, forwarding status and body.

    M6 (chats_mode, /tg-chats only): empty-success and enumeration
    failure must be distinguishable by the client. A 200 whose body
    parses and carries a chats list is annotated enumeration:"ok" (an
    empty list then genuinely means "no chats"). Any non-200 from the
    shim — e.g. the driver throwing "sidebar did not render" — is
    returned as a normalised error with code "chats_unavailable"
    instead of a raw passthrough the client could mistake for an empty
    list, and a missing/non-list chats field is a 502, not an empty
    success.
    """
    url = _proxy_url(bot, shim_path, params)
    if url is None:
        _log("proxy rejected: unknown bot")
        await _send_json(send, 403, _error("unknown bot"), head_only=head_only)
        return
    try:
        status, body = await asyncio.to_thread(_fetch, url)
    except Exception:
        _log("shim unreachable for bot %s" % (bot,))
        if chats_mode:
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "shim unreachable"}, head_only=head_only)
            return
        await _send_json(send, 502, _error("shim unreachable"), head_only=head_only)
        return
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        _log("shim returned non-JSON for bot %s" % (bot,))
        if chats_mode:
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "bad shim response"}, head_only=head_only)
            return
        await _send_json(send, 502, _error("bad shim response"), head_only=head_only)
        return
    if chats_mode:
        if status != 200:
            message = "chats unavailable"
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
                    message = err["message"]
                elif isinstance(err, str) and err:
                    message = err
                elif isinstance(parsed.get("message"), str) and parsed["message"]:
                    message = parsed["message"]
            await _send_json(send, status, {"status": "error", "code": "chats_unavailable", "message": message}, head_only=head_only)
            return
        if not isinstance(parsed, dict) or not isinstance(parsed.get("chats"), list):
            _log("shim returned no chats list for bot %s" % (bot,))
            await _send_json(send, 502, {"status": "error", "code": "chats_unavailable", "message": "bad shim response"}, head_only=head_only)
            return
        parsed["enumeration"] = "ok"
        await _send_json(send, 200, parsed, head_only=head_only)
        return
    await _send_json_raw(send, status, body, head_only=head_only)


# --------------------------------------------------------------------------
# perf-r7 lane-server: /tg-chats server-side cache.
#
# BEFORE (BASELINE.md): a cold /tg-chats cost 7,760 ms — the driver
# browser goes cold on idle-close, and the first call pays re-attach +
# sidebar hydration + up to a 15 s row wait + a possible 2 s retry. That
# was the first and biggest wait on every cold open, and everything else
# queued behind it. Now the last-known thread list is served from memory
# instantly (a few ms) and refreshed in the background (single-flight per
# bot). The response is NEVER served as if fresh when it is not: a
# cached payload carries "stale": true and "cached_at", and the client
# replaces it when the background refresh lands. A list younger than
# _CHATS_CACHE_FRESH_SECONDS is served as fresh ("stale": false) with no
# refresh. The cache holds the FULL list (shim limit=100) and slices per
# request exactly like the shim's pageSlice, so limit/offset behave the
# same live or cached. A new thread invalidates the cache (see
# _serve_stream_status: a status payload carrying new_thread_url drops
# the entry), so the new-thread adoption lookup cannot sit on a stale
# list for longer than one refresh. On a live-fetch failure with no
# cache, the old 502/chats_unavailable behaviour is preserved.
# Keeping the driver browser warm instead was considered and rejected
# for this lane: the idle-close lives in the telegram daemon
# (MUSE_IDLE_TIMEOUT, default 600 s) and exists to save ~1.3 GB of RAM
# per bot; changing it is a deployment decision, not a server change.
# --------------------------------------------------------------------------

_CHATS_CACHE = {}
_CHATS_CACHE_FRESH_SECONDS = 30.0
_CHATS_CACHE_REFRESHING = set()
# Persisted so a server restart does not cold-start /tg-chats into a
# live driver read queued behind a turn (live 2026-12-22: 58.8s miss).
_CHATS_CACHE_FILE = os.environ.get(
    "TG_CHATS_CACHE_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".tg-chats-cache.json"))


def _load_chats_cache():
    try:
        with open(_CHATS_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        for bot, entry in (data or {}).items():
            if isinstance(entry, dict) and isinstance(entry.get("chats"), list):
                _CHATS_CACHE[bot] = {
                    "chats": entry["chats"],
                    "threadUrl": entry.get("threadUrl") or "",
                    # Loaded entries are stale by definition: serve +
                    # background refresh, never block on the driver.
                    "fetched_at": 0.0,
                }
    except Exception:
        pass


def _save_chats_cache():
    try:
        tmp = _CHATS_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({b: {"chats": e["chats"], "threadUrl": e.get("threadUrl") or ""}
                       for b, e in _CHATS_CACHE.items()}, f)
        os.replace(tmp, _CHATS_CACHE_FILE)
    except Exception:
        pass


_load_chats_cache()


def _chats_cache_slice(chats, limit, offset):
    """Slice a full chat list like the shim's pageSlice (limit cap 100)."""
    items = list(chats or [])
    off = offset if isinstance(offset, int) and offset > 0 else 0
    if isinstance(limit, int) and limit > 0:
        return items[off:off + min(limit, 100)]
    return items[off:]


def _chats_cache_payload(chats, total, limit, offset, stale, cached_at, thread_url):
    payload = {
        "chats": chats,
        "total": total,
        "limit": limit,
        "offset": offset,
        "enumeration": "ok",
        "stale": bool(stale),
    }
    if cached_at:
        payload["cached_at"] = cached_at
    if thread_url:
        payload["threadUrl"] = thread_url
    return payload


def _chats_cache_iso(epoch):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    except Exception:
        return ""


async def _fetch_chats_live(bot):
    """Fetch the full thread list from the shim.

    Returns (status, parsed, message): status 200 with the parsed shim
    body on success; otherwise the status to answer with and an error
    message (parsed None). Mirrors _proxy(chats_mode=True) validation:
    non-200, non-JSON, or a missing/non-list chats field is a failure,
    never an empty success.
    """
    url = _proxy_url(bot, "/v1/muse/chats", {"limit": "100", "offset": "0"})
    if url is None:
        return (403, None, "unknown bot")
    try:
        status, body = await asyncio.to_thread(_fetch, url)
    except Exception:
        _log("shim unreachable for bot %s" % (bot,))
        return (502, None, "shim unreachable")
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        _log("shim returned non-JSON for bot %s" % (bot,))
        return (502, None, "bad shim response")
    if status != 200:
        message = "chats unavailable"
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
                message = err["message"]
            elif isinstance(err, str) and err:
                message = err
            elif isinstance(parsed.get("message"), str) and parsed["message"]:
                message = parsed["message"]
        return (status, None, message)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("chats"), list):
        _log("shim returned no chats list for bot %s" % (bot,))
        return (502, None, "bad shim response")
    return (200, parsed, None)


async def _refresh_chats_cache(bot):
    """Background refresh of one bot's cached thread list (single-flight)."""
    if bot in _CHATS_CACHE_REFRESHING:
        return
    _CHATS_CACHE_REFRESHING.add(bot)
    try:
        status, parsed, _message = await _fetch_chats_live(bot)
        if status == 200 and parsed is not None:
            _CHATS_CACHE[bot] = {
                "chats": list(parsed.get("chats") or []),
                "threadUrl": parsed.get("threadUrl") or "",
                "fetched_at": time.time(),
            }
            _save_chats_cache()
    finally:
        _CHATS_CACHE_REFRESHING.discard(bot)


async def _serve_chats(send, bot, params, head_only):
    """GET /tg-chats — cached list instantly, background refresh if stale."""
    _t0 = time.monotonic()
    try:
        limit = int(params.get("limit")) if params.get("limit") not in (None, "") else None
    except (TypeError, ValueError):
        limit = None
    try:
        offset = int(params.get("offset")) if params.get("offset") not in (None, "") else 0
    except (TypeError, ValueError):
        offset = 0
    if isinstance(limit, int) and limit <= 0:
        limit = None
    if not isinstance(offset, int) or offset < 0:
        offset = 0

    now = time.time()
    entry = _CHATS_CACHE.get(bot)
    if entry is not None and params.get("fresh") != "1":
        age = now - entry["fetched_at"]
        cached_at = _chats_cache_iso(entry["fetched_at"])
        chats = _chats_cache_slice(entry["chats"], limit, offset)
        if age < _CHATS_CACHE_FRESH_SECONDS:
            _record_timing("tg-chats", "fresh", (time.monotonic() - _t0) * 1000)
            await _send_json(send, 200, _chats_cache_payload(
                chats, len(entry["chats"]), limit, offset,
                False, cached_at, entry.get("threadUrl")), head_only=head_only)
            return
        _record_timing("tg-chats", "stale", (time.monotonic() - _t0) * 1000)
        await _send_json(send, 200, _chats_cache_payload(
            chats, len(entry["chats"]), limit, offset,
            True, cached_at, entry.get("threadUrl")), head_only=head_only)
        asyncio.create_task(_refresh_chats_cache(bot))
        return

    status, parsed, message = await _fetch_chats_live(bot)
    if status != 200 or parsed is None:
        await _send_json(send, status, {
            "status": "error", "code": "chats_unavailable",
            "message": message or "chats unavailable",
        }, head_only=head_only)
        return
    fetched_at = time.time()
    _CHATS_CACHE[bot] = {
        "chats": list(parsed.get("chats") or []),
        "threadUrl": parsed.get("threadUrl") or "",
        "fetched_at": fetched_at,
    }
    _save_chats_cache()
    chats = _chats_cache_slice(_CHATS_CACHE[bot]["chats"], limit, offset)
    _record_timing("tg-chats", "miss", (time.monotonic() - _t0) * 1000)
    await _send_json(send, 200, _chats_cache_payload(
        chats, len(_CHATS_CACHE[bot]["chats"]), limit, offset,
        False, _chats_cache_iso(fetched_at),
        _CHATS_CACHE[bot]["threadUrl"]), head_only=head_only)


# --------------------------------------------------------------------------
# Round 3: /tg-chat stale-while-revalidate cache.
#
# A chat switch used to pay a full driver open+read every time the
# client cache missed. Now the last-known page for (bot, target, max,
# offset, first_page) is served instantly: fresh (<15 s) as-is, stale
# with "stale": true + single-flight background refresh, max-stale cap
# 10 min (older blocks for fresh). Epoch-guarded commits: invalidation
# bumps the bot epoch FIRST, so a refresh that started before a stream
# finished / approval decided can never commit pre-change data.
# Only 200 schema-valid payloads (messages list) are cached; errors,
# auth pages and wrong-chat results (openedTarget mismatch) never are.
# Session auth is resolved before any cache lookup (entry point), so a
# cache hit never bypasses authentication.
# --------------------------------------------------------------------------

_CHAT_CACHE = {}
_CHAT_CACHE_FRESH_SECONDS = 15.0
_CHAT_CACHE_MAX_STALE_SECONDS = 600.0
_CHAT_CACHE_REFRESHING = set()
_CHAT_CACHE_EPOCH = {}
_CHAT_CACHE_MAX_ENTRIES = 200


def _chat_cache_key(bot, params):
    def _int(name, default):
        try:
            return int(params.get(name))
        except (TypeError, ValueError):
            return default
    max_v = _int("max", 100)
    max_v = max(1, min(max_v, 500))
    offset_v = max(0, _int("offset", 0))
    first_page = params.get("first_page") in ("1", "true")
    return (bot, str(params.get("target") or ""), max_v, offset_v, first_page)


def _invalidate_chat_cache(bot, target=None):
    """Drop cached pages. With a target, only that chat's entries go —
    a finished stream in one chat must not cold-start every other
    chat switch (phone proof: 1-3s per switch after any send).
    Epoch bumps only on full invalidation; targeted drops rely on
    entry removal + commit-time payload validation."""
    if target:
        for key in [k for k in _CHAT_CACHE
                    if k[0] == bot and str(k[1]) == str(target)]:
            _CHAT_CACHE.pop(key, None)
        return
    _CHAT_CACHE_EPOCH[bot] = _CHAT_CACHE_EPOCH.get(bot, 0) + 1
    for key in [k for k in _CHAT_CACHE if k[0] == bot]:
        _CHAT_CACHE.pop(key, None)


def _mark_chats_stale(bot):
    """Keep the list servable (stale-while-revalidate) instead of
    popping it: popping forced the next /tg-chats into a ~3s live
    driver read on reopen."""
    entry = _CHATS_CACHE.get(bot)
    if entry is not None:
        entry["fetched_at"] = 0.0


def _chat_payload_valid(parsed, key):
    if not isinstance(parsed, dict) or not isinstance(parsed.get("messages"), list):
        return False
    opened = parsed.get("openedTarget")
    if opened is not None and str(opened) != key[1]:
        return False  # wrong chat: never cache, never serve as this key
    return True


async def _fetch_chat_live(bot, params):
    url = _proxy_url(bot, "/v1/muse/chat", params)
    if url is None:
        return (403, None)
    try:
        status, body = await asyncio.to_thread(_fetch, url)
    except Exception:
        return (502, None)
    try:
        parsed = json.loads(body.decode("utf-8"))
    except Exception:
        return (502, None)
    return (status, parsed)


def _chat_cache_commit(key, parsed, epoch):
    if _CHAT_CACHE_EPOCH.get(key[0], 0) != epoch:
        return False
    if not _chat_payload_valid(parsed, key):
        return False
    existing = _CHAT_CACHE.get(key)
    now = time.time()
    if existing is not None and existing["fetched_at"] > now:
        return False
    # Stale-paint fix (server half): never commit a shorter page over a
    # longer cached page for the same key — a driver read that raced a
    # just-finished stream can return pre-reply history, and committing
    # it made every later stale serve delete the reply client-side.
    if existing is not None and key[3] == 0:
        old_msgs = existing["payload"].get("messages") or []
        new_msgs = parsed.get("messages") or []
        old_count = existing["payload"].get("count")
        new_count = parsed.get("count")
        old_rank = old_count if isinstance(old_count, int) else len(old_msgs)
        new_rank = new_count if isinstance(new_count, int) else len(new_msgs)
        if new_rank < old_rank or len(new_msgs) < len(old_msgs):
            return False
    _CHAT_CACHE[key] = {"payload": parsed, "fetched_at": now}
    while len(_CHAT_CACHE) > _CHAT_CACHE_MAX_ENTRIES:
        oldest = min(_CHAT_CACHE, key=lambda k: _CHAT_CACHE[k]["fetched_at"])
        _CHAT_CACHE.pop(oldest, None)
    return True


async def _refresh_chat_cache(bot, params, key, epoch):
    if key in _CHAT_CACHE_REFRESHING:
        return
    _CHAT_CACHE_REFRESHING.add(key)
    try:
        status, parsed = await _fetch_chat_live(bot, params)
        if status == 200 and parsed is not None:
            _chat_cache_commit(key, parsed, epoch)
    finally:
        _CHAT_CACHE_REFRESHING.discard(key)


async def _driver_idle(bot):
    """True only when the shim reports queueDepth 0. Unknown = busy
    (prefetch must never contend with a user turn)."""
    url = _proxy_url(bot, "/health", {})
    if url is None:
        return False
    try:
        status, body = await asyncio.to_thread(_fetch, url)
        if status != 200:
            return False
        data = json.loads(body.decode("utf-8"))
        return data.get("queueDepth") == 0 and data.get("idle") is True
    except Exception:
        return False


async def _serve_chat(send, bot, params, head_only):
    """GET /tg-chat with SWR cache; prefetch=1 refused while busy."""
    _t0 = time.monotonic()
    key = _chat_cache_key(bot, params)
    epoch = _CHAT_CACHE_EPOCH.get(bot, 0)
    now = time.time()
    entry = _CHAT_CACHE.get(key)
    if params.get("prefetch") == "1":
        if entry is not None and now - entry["fetched_at"] < _CHAT_CACHE_FRESH_SECONDS:
            _record_timing("tg-chat", "fresh", (time.monotonic() - _t0) * 1000)
            await _send_json(send, 200, dict(entry["payload"], stale=False, cache="fresh"), head_only=head_only)
            return
        if not await _driver_idle(bot):
            await _send_json(send, 409, {"status": "error", "code": "driver_busy"}, head_only=head_only)
            return
    if entry is not None:
        # Stale-always (consensus 2026-12-22): a cached page NEVER
        # blocks behind a turn — fresh=1 and past-max-stale included.
        # Serve labeled stale + single-flight background refresh; the
        # client's monotonic merge + bounded fresh retry converge when
        # the refresh lands. Only a true miss pays the live read.
        age = now - entry["fetched_at"]
        if age < _CHAT_CACHE_FRESH_SECONDS and params.get("fresh") != "1":
            _record_timing("tg-chat", "fresh", (time.monotonic() - _t0) * 1000)
            await _send_json(send, 200, dict(entry["payload"], stale=False, cache="fresh"), head_only=head_only)
            return
        if params.get("prefetch") != "1":
            _record_timing("tg-chat", "stale", (time.monotonic() - _t0) * 1000)
            await _send_json(send, 200, dict(
                entry["payload"], stale=True, cache="stale",
                cached_at=_chats_cache_iso(entry["fetched_at"])), head_only=head_only)
            asyncio.create_task(_refresh_chat_cache(bot, dict(params), key, epoch))
            return
    status, parsed = await _fetch_chat_live(bot, params)
    if status != 200 or parsed is None or not _chat_payload_valid(parsed, key):
        if parsed is not None and status == 200:
            await _send_json(send, 502, _error("bad shim response"), head_only=head_only)
        elif parsed is not None:
            await _send_json(send, status, parsed, head_only=head_only)
        else:
            await _send_json(send, 502, _error("shim unreachable"), head_only=head_only)
        return
    committed = _chat_cache_commit(key, parsed, epoch)
    _record_timing("tg-chat", "miss", (time.monotonic() - _t0) * 1000)
    if not committed and entry is not None and key[3] == 0:
        # Live read came back shorter than cache (raced a stream):
        # serve the longer cached page, labeled stale so the client
        # retries fresh, instead of deleting the reply on screen.
        await _send_json(send, 200, dict(
            entry["payload"], stale=True, cache="stale",
            cached_at=_chats_cache_iso(entry["fetched_at"])), head_only=head_only)
        return
    await _send_json(send, 200, dict(parsed, stale=False, cache="miss"), head_only=head_only)


async def _serve_approvals(send, bot, head_only):
    """GET /tg-approvals — the Mini App Approvals view.

    2026-12-01 cards fix: this used to raw-proxy the shim's
    /v1/muse/approval, so the Mini App only ever saw the bare card
    text ("25 tasks need review"). It now goes through tg_panel
    ._read_approval, which merges the probed details/title/buttons
    for Review-only cards (one Review-click probe per distinct
    approval text, cached 120 s server-side) and returns
    {approval, needsApproval, threadUrl, title, details, buttons}.
    The decide path is untouched: approval_text stays the raw card
    text, which is what the changed-text guard compares against.
    """
    try:
        reachable, pending = await asyncio.to_thread(_read_approval, bot)
    except Exception:
        reachable, pending = False, None
    if not reachable:
        await _send_json(send, 502, _error("shim unreachable"), head_only=head_only)
        return
    if not pending:
        await _send_json(send, 200, {
            "approval": None,
            "needsApproval": False,
            "threadUrl": "",
        }, head_only=head_only)
        return
    await _send_json(send, 200, {
        "approval": pending.get("text"),
        "needsApproval": True,
        "threadUrl": pending.get("threadUrl") or "",
        "title": pending.get("title") or "",
        "details": pending.get("details"),
        "buttons": pending.get("buttons") or [],
    }, head_only=head_only)



_ATTACHMENT_CACHE = {}
_ATTACHMENT_CACHE_MAX_BYTES = 64 * 1024 * 1024


def _attachment_cache_get(key):
    entry = _ATTACHMENT_CACHE.get(key)
    if entry is not None:
        _ATTACHMENT_CACHE[key] = _ATTACHMENT_CACHE.pop(key)  # LRU touch
    return entry


def _attachment_cache_put(key, mime, raw):
    _ATTACHMENT_CACHE.pop(key, None)
    _ATTACHMENT_CACHE[key] = (mime, raw)
    total = sum(len(v[1]) for v in _ATTACHMENT_CACHE.values())
    while _ATTACHMENT_CACHE and (len(_ATTACHMENT_CACHE) > 32 or total > _ATTACHMENT_CACHE_MAX_BYTES):
        old = next(iter(_ATTACHMENT_CACHE))
        total -= len(_ATTACHMENT_CACHE.pop(old)[1])


async def _serve_attachment(send, qs, bot, head_only):
    """Authenticated image proxy: fetch via shim page session, serve bytes.

    Session token already validated by caller. URL allowlist enforced
    again in driver (https muse.ai or blob: only, size cap)."""
    import base64 as _b64
    url = _first(qs, "url") or ""
    # Byte cache keyed by bot+URL: blob: URLs die on navigation, but
    # bytes fetched once (driver caches at scrape time) serve forever.
    cache_key = hashlib.sha256(("%s\n%s" % (bot, url)).encode()).hexdigest()
    cached = _attachment_cache_get(cache_key)
    if cached is not None:
        mime, raw = cached
        headers = [(b"content-type", mime.encode()),
                   (b"content-length", str(len(raw)).encode()),
                   (b"cache-control", b"private, max-age=3600")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if head_only else raw})
        return
    proxy = _proxy_url(bot, "/v1/muse/attachment", {"url": url})
    if not proxy:
        await _send_json(send, 400, _error("bad bot"), head_only=head_only)
        return
    try:
        def _fetch():
            with urllib.request.urlopen(proxy, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        data = await asyncio.to_thread(_fetch)
        raw = _b64.b64decode(data.get("b64") or "", validate=True)
        if not raw or len(raw) > 15 * 1024 * 1024:
            raise ValueError("bad attachment")
        mime = str(data.get("mime") or "application/octet-stream")
        if not (mime.startswith("image/") or mime.startswith("video/") or mime == "application/pdf"):
            mime = "application/octet-stream"
    except Exception:
        await _send_json(send, 502, _error("attachment unavailable"), head_only=head_only)
        return
    _attachment_cache_put(cache_key, mime, raw)
    headers = [(b"content-type", mime.encode()),
               (b"content-length", str(len(raw)).encode()),
               (b"cache-control", b"private, max-age=3600")]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": b"" if head_only else raw})

async def _serve_media_file(send, qs, bot, head_only):
    name = _first(qs, "name") or ""
    resolved = _safe_media_path(name)
    if resolved is None:
        _log("media file rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("invalid name"), head_only=head_only)
        return
    if not os.path.isfile(resolved):
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return
    data = await asyncio.to_thread(_read_file, resolved)
    if data is None:
        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return
    content_type = _content_type_for(name)
    quoted = urllib.parse.quote(os.path.basename(resolved))
    disposition = 'attachment; filename="%s"' % (quoted,)
    await _send_bytes(
        send,
        200,
        data,
        content_type,
        extra_headers=[(b"content-disposition", disposition.encode("latin-1"))],
        head_only=head_only,
    )


async def _serve_stream_status(send, qs, bot, user_id, head_only):
    stream_id = _first(qs, "stream_id") or ""
    record = _get_stream(stream_id)
    if record is None:
        await _send_json(send, 410, _error("stream gone"), head_only=head_only)
        return
    if not _same_bot(record.get("bot"), bot):
        _log("stream status rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another bot"), head_only=head_only)
        return
    # M5: streams are scoped per session/user, not per bot. A missing
    # user on either side never matches (None == None must not authorize).
    if record.get("user_id") != user_id:
        _log("stream status rejected for bot %s: wrong user" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another user"), head_only=head_only)
        return
    if record.get("done"):
        _invalidate_chat_cache(bot, record.get("chat"))
    try:
        seq = int(record.get("seq") or 0)
    except Exception:
        seq = 0
    payload = {
        "status": "ok",
        "done": bool(record.get("done")),
        "error": record.get("error"),
        "seq": seq,
        "phase": record.get("phase") or ("done" if record.get("done") else "thinking"),
    }
    # Round B (New chat): status payload must carry new_thread_url/id too,
    # so a turn finishing via the status poll (dropped SSE, re-attach after
    # reopen) can still adopt the new thread. Fields live on the record
    # (tg_stream.py sets them from the shim thread event).
    new_thread_url = record.get("new_thread_url")
    if isinstance(new_thread_url, str) and new_thread_url:
        payload["new_thread_url"] = new_thread_url
        new_thread_id = record.get("new_thread_id")
        if isinstance(new_thread_id, str) and new_thread_id:
            payload["new_thread_id"] = new_thread_id
        # perf-r7: a new thread exists that the cached thread list cannot
        # know about yet — drop the cache so the next /tg-chats goes live
        # instead of serving a list without it.
        _mark_chats_stale(bot)
        _invalidate_chat_cache(bot, new_thread_url)
    await _send_json(send, 200, payload, head_only=head_only)


async def _serve_stream_active(send, qs, bot, user_id, head_only):
    stream_id = _find_active_stream(bot, user_id)
    if stream_id is None:
        await _send_json(send, 200, {"status": "ok", "active": False}, head_only=head_only)
        return
    record = _get_stream(stream_id)
    if record is None:
        await _send_json(send, 200, {"status": "ok", "active": False}, head_only=head_only)
        return
    if not _same_bot(record.get("bot"), bot):
        _log("stream active rejected for bot %s" % (bot,))
        await _send_json(send, 403, _error("stream belongs to another bot"), head_only=head_only)
        return
    await _send_json(send, 200, {"status": "ok", "active": True, "stream_id": stream_id, "chat": record.get("chat"), "phase": record.get("phase")}, head_only=head_only)


_APPROVE_CLAIMS = {}
_APPROVE_CLAIMS_LOCK = threading.Lock()
_APPROVE_CLAIM_TTL_S = 600


def _approve_claim(bot, user_id, decision, sig, idem_key):
    """Atomic approve claim. Returns (state, stored) where state is
    'claimed' (caller decides), 'replay' (stored result), or
    'inflight' (another key is deciding this approval)."""
    now = time.time()
    with _APPROVE_CLAIMS_LOCK:
        for k in [k for k, v in _APPROVE_CLAIMS.items()
                  if now - v.get("at", 0) > _APPROVE_CLAIM_TTL_S]:
            _APPROVE_CLAIMS.pop(k, None)
        by_key = _APPROVE_CLAIMS.get(("key", bot, user_id, idem_key))
        if by_key and by_key.get("state") == "done":
            return "replay", by_key.get("result")
        by_sig = _APPROVE_CLAIMS.get(("sig", bot, sig))
        if by_sig:
            if by_sig.get("state") == "done":
                return "replay", by_sig.get("result")
            return "inflight", None
        rec = {"state": "inflight", "at": now, "decision": decision}
        _APPROVE_CLAIMS[("key", bot, user_id, idem_key)] = rec
        _APPROVE_CLAIMS[("sig", bot, sig)] = rec
        return "claimed", rec


def _approve_claim_finish(rec, status_code, payload):
    with _APPROVE_CLAIMS_LOCK:
        rec["state"] = "done"
        rec["at"] = time.time()
        rec["result"] = (status_code, payload)


async def _handle_approve_decide(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return

    token = body.get("token")
    try:
        bot, user_id = _resolve_session_token(token)
    except Exception:
        bot, user_id = None, None
    if not bot:
        await _send_json(send, 403, _error("invalid session"))
        return
    if bot not in SHIM_PORTS:
        await _send_json(send, 403, _error("unknown bot"))
        return

    raw_decision = body.get("decision")
    decision = shim_decide.normalize_decision(raw_decision) if isinstance(raw_decision, str) else None
    if decision is None:
        if isinstance(raw_decision, str) and shim_decide.is_review_decision(raw_decision):
            await _send_json(send, 400, _error(
                "Review isn't a decision — choose Approve once, Always approve, or Deny."))
        else:
            await _send_json(send, 400, _error("unknown decision"))
        return

    approval_text = body.get("approval_text")
    seen = approval_text if isinstance(approval_text, str) and approval_text else None

    try:
        reachable, pending = await asyncio.to_thread(_read_approval, bot)
    except Exception:
        reachable, pending = False, None

    # Evidence (2026-12-01 Always audit): Mini App decides used to leave
    # NO trace — no status file, no log line — so an Always tap that
    # failed with nobutton was indistinguishable from one that worked.
    # Every outcome below now writes an approve-status record (same dir
    # and format as the Web App form) and a log line. Token values are
    # never written to either.
    def _record(status, extra=None):
        key = "miniapp-%s-%s-%s" % (
            bot, time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
            secrets.token_hex(4))
        rec = {"status": status, "at": _now(), "user_id": user_id,
               "bot": bot, "decision": decision,
               "label": DECISIONS[decision]["label"]}
        if extra:
            rec.update(extra)
        try:
            _write_status(key, rec)
        except Exception:
            pass
        try:
            _log("miniapp decide bot=%s decision=%s status=%s" % (
                bot, decision, status))
        except Exception:
            pass

    if reachable and pending is None:
        _record("expired")
        await _send_json(send, 200, {
            "status": "expired",
            "message": shim_decide.expired_message(bot),
        })
        return

    pending_text = pending.get("text") if isinstance(pending, dict) else None
    # "Changed" is judged on the STABLE signature, not the raw text
    # (2026-12-01): a "25 tasks need review" card becomes "24 tasks need
    # review" when one task is decided, and the old exact-text compare
    # dropped the owner's next tap as "changed" even though it was the
    # same approval type. Only a genuinely different approval re-prompts.
    if (seen is not None and pending_text is not None
            and shim_decide.approval_signature(pending_text)
            != shim_decide.approval_signature(seen)):
        _record("changed")
        await _send_json(send, 200, {
            "status": "changed",
            "message": "That approval changed while you were looking — please refresh.",
        })
        return

    _sig = shim_decide.approval_signature(pending_text or seen or "")
    _idem = body.get("idempotency_key")
    if not isinstance(_idem, str) or not _idem or len(_idem) > 128:
        _idem = hashlib.sha256(
            ("%s|%s|%s|%s" % (bot, user_id, decision, _sig)).encode()
        ).hexdigest()
    _claim_state, _claim = _approve_claim(bot, user_id, decision, _sig, _idem)
    if _claim_state == "replay" and _claim:
        await _send_json(send, _claim[0], _claim[1])
        return
    if _claim_state == "inflight":
        await _send_json(send, 409, {
            "status": "in_progress",
            "message": "That approval is already being decided."})
        return
    card_text = pending_text or seen or ""
    # Probed details (title + full request) when _read_approval already
    # fetched them: the button list alone may hide the permission rows,
    # so the always-allow record/match is scoped
    # on the details text too. Empty when the card carries no details.
    extra_labels = ""
    if isinstance(pending, dict):
        extra_labels = "\n".join(
            str(pending.get(k)) for k in ("title", "details")
            if isinstance(pending.get(k), str) and pending.get(k).strip())
    spec = DECISIONS[decision]
    if decision == shim_decide.APPROVE_ALWAYS:
        # Always goes through the shared fallback (see shim_decide):
        # Muse's scheduled-task review dialog has no Always button, so
        # a bare always decide would fail nobutton and decide nothing.
        # The helper records the always-allow and decides the current
        # card once instead, so one tap stops the repeats.
        _ok2, kind, detail, info = await asyncio.to_thread(
            shim_decide.decide_user_always,
            bot, card_text,
            lambda a, al: _decide(bot, a, al),
            user_id, "miniapp", extra_labels)
    else:
        _ok2, kind, detail = await asyncio.to_thread(
            _decide, bot, spec["approve"], spec["always"]
        )
        info = {"fallback_once": False, "note": ""}

    if kind == "ok":
        followup = []
        try:
            followup = await asyncio.to_thread(
                shim_decide.followup_read,
                "http://127.0.0.1:%d/v1/muse/read" % SHIM_PORTS[bot],
                timeout=10,
                settle_seconds=1,
            )
        except Exception:
            followup = []
        payload = {
            "status": "ok",
            "decision": decision,
            "label": spec["label"],
        }
        if info.get("note"):
            payload["note"] = info["note"]
        if info.get("fallback_once"):
            payload["fallback_once"] = True
        if followup:
            payload["followup"] = followup
        _record("ok", {"fallback_once": bool(info.get("fallback_once")),
                       "note": info.get("note", ""),
                       "task": info.get("task")})
        _approve_claim_finish(_claim, 200, payload)
        _invalidate_chat_cache(bot)
        await _send_json(send, 200, payload)
        return

    if kind == "expired":
        _record("expired")
        _p = {"status": "expired",
              "message": shim_decide.expired_message(bot)}
        _approve_claim_finish(_claim, 200, _p)
        await _send_json(send, 200, _p)
        return

    if kind == "nobutton":
        _record("nobutton", {"reason": detail})
        await _send_json(send, 200, {
            "status": "nobutton",
            "message": _nobutton_text(detail),
        })
        return

    _record("error", {"reason": detail})
    await _send_json(send, 502, {
        "status": "error",
        "message": shim_decide.error_message(detail),
    })


async def _handle_secure_submit_app(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return

    token = body.get("token")
    try:
        session_bot, user_id = _resolve_session_token(token)
    except Exception:
        session_bot, user_id = None, None
    if not session_bot:
        await _send_json(send, 403, _error("invalid session"))
        return

    bot_raw = body.get("bot")
    try:
        bot = canonical_bot(bot_raw)
    except Exception:
        bot = None
    if not bot or bot != session_bot:
        await _send_json(send, 400, _error("unknown bot"))
        return

    purpose = body.get("purpose")
    created = body.get("created")
    if (
        not isinstance(purpose, str)
        or not purpose
        or not isinstance(created, str)
        or not created
    ):
        await _send_json(send, 400, _error("unknown request"))
        return

    site = body.get("site")
    username = body.get("username")
    password = body.get("password")
    site = site.strip() if isinstance(site, str) else ""
    username = username.strip() if isinstance(username, str) else ""
    password = password if isinstance(password, str) else ""  # never strip: the form saves the password verbatim

    if not site:
        await _send_json(send, 400, {"status": "error", "error": "no site received"})
        return
    if not username:
        await _send_json(send, 400, {"status": "error", "error": "no username received"})
        return
    if not password:
        await _send_json(send, 400, {"status": "error", "error": "no password received"})
        return

    init_data = body.get("initData")
    try:
        ok, init_user_id, err = _validate_init_data(init_data, _read_bot_token(bot))
    except Exception:
        ok, init_user_id, err = False, None, None
    if not ok or init_user_id != ALLOWED_USER_ID:
        await _send_json(send, 403, {
            "status": "error",
            "error": err or "not authorised",
        })
        return

    try:
        setup, ferr = find_pending_request_token(bot, purpose, created)
    except Exception:
        setup, ferr = None, "none"

    if ferr == "none":
        await _send_json(send, 403, {
            "status": "error",
            "error": "invalid or expired link",
        })
        return
    if ferr == "ambiguous":
        await _send_json(send, 400, {
            "status": "error",
            "error": "ambiguous request",
        })
        return
    if ferr is not None or not setup:
        await _send_json(send, 403, {
            "status": "error",
            "error": "invalid or expired link",
        })
        return

    status, payload = submit_credential(
        setup, bot, purpose, False, site, username, password, init_user_id
    )
    _log("secure submit for bot %s -> %s" % (bot, status))
    await _send_json(send, status, payload)


async def _read_raw_body(receive, send, limit):
    chunks, total = [], 0
    while True:
        message = await receive()
        if message.get("type") != "http.request":
            break
        chunk = message.get("body") or b""
        total += len(chunk)
        if total > limit:
            await _send_json(send, 413, _error("body too large"))
            return None
        if chunk:
            chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _parse_multipart(raw, content_type):
    """Minimal multipart parser: returns {name: (filename, bytes)}."""
    m = __import__("re").search(r"boundary=([^;]+)", content_type or "")
    if not m:
        return {}
    boundary = m.group(1).strip().strip('"').encode()
    parts = {}
    for seg in raw.split(b"--" + boundary):
        if b"\r\n\r\n" not in seg:
            continue
        head, data = seg.split(b"\r\n\r\n", 1)
        if data.endswith(b"\r\n"):
            data = data[:-2]
        nm = __import__("re").search(rb'name="([^"]+)"', head)
        if not nm:
            continue
        fn = __import__("re").search(rb'filename="([^"]*)"', head)
        parts[nm.group(1).decode()] = (
            fn.group(1).decode() if fn else None, data)
    return parts


def _auth_from_fields(fields):
    token = (fields.get("token") or (None, b""))[1].decode("utf-8", "replace")
    try:
        return _resolve_session_token(token)
    except Exception:
        return None, None


async def _handle_visibility(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return
    try:
        bot, user_id = _resolve_session_token(body.get("token"))
    except Exception:
        bot, user_id = None, None
    if not bot:
        await _send_json(send, 403, _error("invalid session"))
        return
    set_visibility(bot, user_id, bool(body.get("visible")))
    await _send_json(send, 200, {"status": "ok"})


_WHISPER_MODEL = None


def _whisper_model():
    global _WHISPER_MODEL
    if _WHISPER_MODEL is None:
        from faster_whisper import WhisperModel
        _WHISPER_MODEL = WhisperModel(
            os.environ.get("WHISPER_MODEL", "tiny"),
            device="cpu", compute_type="int8")
    return _WHISPER_MODEL


async def _handle_voice_transcribe(receive, send, scope):
    raw = await _read_raw_body(receive, send, 26 * 1024 * 1024)
    if raw is None:
        return
    ctype = dict((k.decode("latin-1").lower(), v.decode("latin-1"))
                 for k, v in scope.get("headers") or ()).get("content-type", "")
    fields = _parse_multipart(raw, ctype)
    bot, _uid = _auth_from_fields(fields)
    if not bot:
        await _send_json(send, 403, _error("invalid session"))
        return
    audio = fields.get("audio")
    if not audio or not audio[1]:
        await _send_json(send, 400, _error("missing audio"))
        return
    def _transcribe(data):
        # faster-whisper 1.2.1 + PyAV 19: model.transcribe(path) throws
        # TypeError (metadata_errors kwarg). Decode with ffmpeg to 16kHz
        # mono float32 and hand transcribe a numpy array, same as the
        # daemon's transcribe_voice. Model is cached process-wide:
        # reloading it per request added ~1.4s to every voice note.
        import subprocess
        import tempfile
        model = _whisper_model()
        fd, path = tempfile.mkstemp(suffix=".webm")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            proc = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", path,
                 "-ar", "16000", "-ac", "1", "-f", "f32le", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
            if proc.returncode != 0 or not proc.stdout:
                raise RuntimeError("ffmpeg decode failed")
            import numpy
            audio = numpy.frombuffer(proc.stdout, dtype=numpy.float32)
            segments, _info = model.transcribe(audio, language="en")
            return " ".join(seg.text for seg in segments).strip()
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    try:
        text = await asyncio.to_thread(_transcribe, audio[1])
    except Exception:
        _log("voice transcribe failed bot=%s" % bot)
        await _send_json(send, 503, _error("transcription unavailable"))
        return
    await _send_json(send, 200, {"status": "ok", "transcript": text})


async def _handle_speak(receive, send):
    body = await _read_json_body(receive, send)
    if body is None:
        return
    try:
        bot, _uid = _resolve_session_token(body.get("token"))
    except Exception:
        bot = None
    if not bot or bot not in SHIM_PORTS:
        await _send_json(send, 403, _error("invalid session"))
        return
    text = body.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 4000:
        await _send_json(send, 400, _error("missing text"))
        return
    def _speak():
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/muse/speech" % SHIM_PORTS[bot],
            data=json.dumps({"text": text}).encode(),
            headers={"content-type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=240) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        path = data.get("file")
        if not path or not os.path.exists(path):
            raise RuntimeError("no speech file")
        with open(path, "rb") as f:
            return f.read(), data.get("mime") or "audio/mpeg"
    try:
        audio, mime = await asyncio.to_thread(_speak)
    except Exception:
        _log("speak failed bot=%s" % bot)
        await _send_json(send, 503, _error("speech unavailable"))
        return
    await _send_bytes(send, 200, audio, mime)


async def _handle_upload(receive, send, scope):
    raw = await _read_raw_body(receive, send, 26 * 1024 * 1024)
    if raw is None:
        return
    ctype = dict((k.decode("latin-1").lower(), v.decode("latin-1"))
                 for k, v in scope.get("headers") or ()).get("content-type", "")
    fields = _parse_multipart(raw, ctype)
    bot, _uid = _auth_from_fields(fields)
    if not bot or bot not in SHIM_PORTS:
        await _send_json(send, 403, _error("invalid session"))
        return
    filepart = fields.get("file")
    if not filepart or not filepart[1]:
        await _send_json(send, 400, _error("missing file"))
        return
    # Rebuild a clean single-part multipart for the shim attach endpoint
    # (never forward the session token to the shim).
    boundary = "tgminiapp" + secrets.token_hex(8)
    name = os.path.basename(filepart[0] or "file").replace('"', "")
    body = (("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
             "filename=\"%s\"\r\nContent-Type: application/octet-stream"
             "\r\n\r\n") % (boundary, name)).encode() + filepart[1] + \
        ("\r\n--%s--\r\n" % boundary).encode()
    def _attach():
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/muse/upload" % SHIM_PORTS[bot],
            data=body, method="POST",
            headers={"content-type": "multipart/form-data; boundary=" + boundary})
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    try:
        status, data = await asyncio.to_thread(_attach)
    except urllib.error.HTTPError as exc:
        status, data = exc.code, exc.read()
    except Exception:
        await _send_json(send, 503, _error("upload unavailable"))
        return
    await _send_json_raw(send, status, data)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

async def handle_tg_miniapp(scope, receive, send):
    try:
        if scope.get("type") != "http":
            return False
        path = scope.get("path") or ""
        owned = _is_own_path(path)
    except Exception:
        return False

    if not owned:
        return False

    _REQ_HEADERS.set(scope.get("headers") or ())
    try:
        method = (scope.get("method") or "GET").upper()
        if method == "POST":
            if path not in ("/tg-approvals-decide", "/tg-secure-submit-app", "/tg-visibility", "/tg-voice-transcribe", "/tg-speak", "/tg-upload"):
                await _send_json(send, 405, _error("method not allowed"), head_only=False)
                return True
            head_only = False
        elif method in ("GET", "HEAD"):
            if path in ("/tg-approvals-decide", "/tg-secure-submit-app"):
                await _send_json(send, 405, _error("method not allowed"), head_only=False)
                return True
            head_only = method == "HEAD"
        else:
            await _send_json(send, 405, _error("method not allowed"), head_only=False)
            return True

        raw_query = scope.get("query_string") or b""
        if isinstance(raw_query, bytes):
            raw_query = raw_query.decode("latin-1")
        qs = urllib.parse.parse_qs(raw_query, keep_blank_values=True)

        if path == "/tg-app" or path.startswith("/tg-app/"):
            await _serve_static(path, qs, send, head_only, headers=scope.get("headers"))
            return True

        if path == "/tg-approvals-decide":
            await _handle_approve_decide(receive, send)
            return True

        if path == "/tg-secure-submit-app":
            await _handle_secure_submit_app(receive, send)
            return True

        if path == "/tg-visibility":
            await _handle_visibility(receive, send)
            return True

        if path == "/tg-voice-transcribe":
            await _handle_voice_transcribe(receive, send, scope)
            return True

        if path == "/tg-speak":
            await _handle_speak(receive, send)
            return True

        if path == "/tg-upload":
            await _handle_upload(receive, send, scope)
            return True

        token = _first(qs, "token")
        bot = _session_bot(token)
        if not bot:
            await _send_json(send, 403, _error("invalid session"), head_only=head_only)
            return True

        if path == "/tg-chats":
            params = {}
            for key in ("limit", "offset"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            await _serve_chats(send, bot, params, head_only)
            return True

        if path == "/tg-chat":
            params = {}
            for key in ("target", "max", "offset", "prefetch"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            # perf-r7: first page (offset 0) defaults to the driver's
            # cheap first-page read (paint from the DOM window, capped
            # scroll sweep); an explicit first_page=0 opts back into the
            # full sweep. Older pages keep the full sweep.
            first_page = _first(qs, "first_page")
            offset_value = params.get("offset")
            if first_page is not None and first_page != "":
                params["first_page"] = first_page
            elif offset_value is None or offset_value == "0":
                params["first_page"] = "1"
            await _serve_chat(send, bot, params, head_only)
            return True

        if path == "/tg-media":
            params = {}
            for key in ("target", "download"):
                value = _first(qs, key)
                if value is not None and value != "":
                    params[key] = value
            await _proxy(send, bot, "/v1/muse/media", params, head_only)
            return True

        if path == "/tg-attachment":
            await _serve_attachment(send, qs, bot, head_only)
            return True

        if path == "/tg-media-file":
            await _serve_media_file(send, qs, bot, head_only)
            return True

        if path == "/tg-stream-status":
            await _serve_stream_status(send, qs, bot, _session_user(token), head_only)
            return True

        if path == "/tg-stream-active":
            await _serve_stream_active(send, qs, bot, _session_user(token), head_only)
            return True

        if path == "/tg-approvals":
            await _serve_approvals(send, bot, head_only)
            return True

        if path == "/tg-secure-requests":
            await _send_json(send, 200, {
                "status": "ok",
                "requests": list_pending_requests(),
            }, head_only)
            return True

        await _send_json(send, 404, _error("not found"), head_only=head_only)
        return True

    except Exception:
        _log("internal error while handling request")
        try:
            await _send_json(send, 500, _error("internal error"), head_only=False)
        except Exception:
            pass
        return True