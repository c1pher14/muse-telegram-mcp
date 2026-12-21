"""Multi-bot one-time Telegram Web App secure password form, mounted on the
MCP server (port 8443).

Routes (public, guarded by a one-time token + Telegram initData validation):
  GET  /tg-secure?setup=<token>&bot=<bot>&purpose=<label>
       -> Telegram Web App HTML (password form) for that bot/purpose
  POST /tg-secure-submit
       -> validate setup token + Telegram initData against THAT bot's token
          (HMAC-SHA256, user must be the owner), save ONLY the password to that
          bot's file (0600), invalidate the token
  GET  /tg-secure-status?setup=<token> -> status JSON for that submission

Bots (bot slug -> Telegram bot token source) come from the BOTS_JSON
registry: the BOTS_JSON environment variable (a JSON object) or the file
named by BOTS_JSON_FILE — see mcp/bots.example.json for the format. Each bot
reads its token from <BOT_TOKEN_DIR>/<slug>/token.env (BOT_TOKEN_DIR
defaults to ./tokens), or from the JSON file named by TOKEN_JSON_FILE
when its registry entry sets "token_source": "json".

One-time tokens are per-submission, scoped to one bot + one purpose:
  <TG_SECURE_DIR>/tokens/<token>.json  (0600)
  {"bot": "<bot>", "purpose": "<label>", "created": "<iso>"}
Passwords land per-bot:
  <TG_SECURE_DIR>/<bot>/password.txt   (0600, dir 0700)
  <TG_SECURE_DIR>/<bot>/status.json    (0600)
TG_SECURE_DIR defaults to ./tg-secure; set it to choose another directory.

Backward compat (legacy): the original single global form-token
(<TG_SECURE_DIR>/form-token) is still honoured for the legacy bot when no
per-submission token matches; it saves to BOTH the legacy
<TG_SECURE_DIR>/password.txt and that bot's per-bot file.

The password is held in memory only during the request and written once.
It is never logged and never returned in any response. Only the owner
(Telegram user id from the OWNER_ID environment variable, no default)
may submit, for every bot, enforced by
initData signature validation against that bot's own token.

initData validation (Telegram WebApp spec — do NOT regress):
  secret = HMAC-SHA256(key=b"WebAppData", msg=bot_token)
  calc   = HMAC-SHA256(key=secret, msg=data_check_string)
  data_check_string = "\\n".join(sorted "key=value" pairs, excluding hash)
  NOTE: SHA256(bot_token) as the secret is WRONG (that was the 2026-11-18
  "bad initData signature" bug); the secret is HMAC with key "WebAppData".
"""
import hashlib
import hmac
import html as html_lib
import json
import os
import threading
import secrets
import time
import urllib.parse

BASE_DIR = os.environ.get("TG_SECURE_DIR", "./tg-secure")
TOKEN_DIR = os.path.join(BASE_DIR, "tokens")
# Pending credential-request registry (the 'something to fill' record).
# One entry per one-time token, keyed by the token value itself:
#   <TG_SECURE_DIR>/requests/<token>.json  (0600, dir 0700)
#   {"bot": ..., "purpose": ..., "created": <iso>, "status": "pending"|"filled",
#    "filled_at": <iso>|null, "filled_by": <user_id>|null,
#    "site": <url>|null, "username": <username>|null}
# Site + username are written at submit time (Option B, 2026-11-24) so
# the secure-store fill worker can read them from the entry itself.
# A submit whose entry is already 'filled' is refused loudly ('nothing to
# fill') and the password is never saved. Legacy tokens predate the
# registry and skip the check.
REQUEST_DIR = os.path.join(BASE_DIR, "requests")
LEGACY_TOKEN_FILE = os.path.join(BASE_DIR, "form-token")
LEGACY_PASSWORD_FILE = os.path.join(BASE_DIR, "password.txt")
LEGACY_STATUS_FILE = os.path.join(BASE_DIR, "status.json")


def _load_bots():
    """Load the bot registry from BOTS_JSON (a JSON string) or
    BOTS_JSON_FILE (path to a JSON file, e.g. mcp/bots.example.json).

    Returns {slug: {"display_name": ..., "shim_port": int, ...}}.
    With neither set (or on an unreadable value), defaults to a single
    example bot so the module stays importable without configuration.
    """
    data = None
    raw = os.environ.get("BOTS_JSON")
    if raw:
        try:
            data = json.loads(raw)
        except Exception:
            data = None
    if data is None:
        path = os.environ.get("BOTS_JSON_FILE")
        if path:
            try:
                with open(path, "r") as fh:
                    data = json.load(fh)
            except Exception:
                data = None
    if not isinstance(data, dict) or not data:
        data = None
    if data is None:
        return {"example-bot": {"display_name": "Example Bot",
                                "shim_port": 8791}}
    out = {}
    for slug, entry in data.items():
        if not isinstance(slug, str) or not slug.strip():
            continue
        if not isinstance(entry, dict):
            entry = {}
        out[slug.strip()] = entry
    return out or {"example-bot": {"display_name": "Example Bot",
                                   "shim_port": 8791}}


# Bot registry (slug -> {"display_name", "shim_port", ...}), from
# BOTS_JSON / BOTS_JSON_FILE, defaulting to one example bot.
BOTS = _load_bots()
# Bot slug -> loopback Muse shim port, for the modules that route to a
# bot's shim (tg_stream, tg_approve_form, tg_panel, tg_miniapp).
SHIM_PORTS = {slug: int(entry["shim_port"]) for slug, entry in BOTS.items()
              if isinstance(entry.get("shim_port"), int)}


def _owner_id_from_env():
    """The owner's Telegram user id, from OWNER_ID. No hardcoded
    default: importing this module without OWNER_ID set is an error."""
    raw = os.environ.get("OWNER_ID")
    if raw is None or not str(raw).strip():
        raise RuntimeError(
            "OWNER_ID environment variable is not set: set it to the "
            "Telegram user id of the owner (no default is provided).")
    try:
        return int(str(raw).strip())
    except ValueError:
        raise RuntimeError(
            "OWNER_ID environment variable is not a valid Telegram user "
            "id: %r" % (raw,))


ALLOWED_USER_ID = _owner_id_from_env()
MAX_AUTH_AGE_S = 86400
# SECURITY (fullpass 2026-11-30, F4): cap on request bodies read by
# _read_body (tg_stream/tg_miniapp already cap at 64 KiB).
MAX_BODY_BYTES = 64 * 1024
# SECURITY (fullpass 2026-11-30, F5): one-time setup tokens never
# expired. 24h bounds a leaked link; the bot re-issues on request.
TOKEN_TTL_S = 24 * 3600

# Directory holding per-bot token files (<BOT_TOKEN_DIR>/<slug>/token.env).
# Relative default; never a fixed home directory.
BOT_TOKEN_DIR = os.environ.get("BOT_TOKEN_DIR", "./tokens")
# Optional JSON file mapping bot slug -> {"token": ...}, for bots whose
# token does not live in a per-bot .env file. No default: unset means
# no JSON token source exists.
TOKEN_JSON_FILE = os.environ.get("TOKEN_JSON_FILE")

# Bot slug -> (token source kind, path). "env" = TELEGRAM_BOT_TOKEN= in a
# .env file; "botsjson" = {"<slug>": {"token": ...}} JSON.
BOT_TOKEN_SOURCES = {}
for _slug, _entry in BOTS.items():
    if _entry.get("token_source") == "json" and TOKEN_JSON_FILE:
        BOT_TOKEN_SOURCES[_slug] = ("botsjson", TOKEN_JSON_FILE)
    else:
        _token_file = _entry.get("token_file")
        BOT_TOKEN_SOURCES[_slug] = (
            "env",
            _token_file or os.path.join(BOT_TOKEN_DIR, _slug, "token.env"))
# Aliases accepted in the URL; canonicalised to the registry key.
# (Identity by default; operators may add short aliases here.)
BOT_ALIASES = {slug: slug for slug in BOTS}
# Default purpose label per bot when the sender does not give one.
DEFAULT_PURPOSES = {
    slug: "%s account password" % (entry.get("display_name") or slug)
    for slug, entry in BOTS.items()
}
# The legacy global form-token maps to the first configured bot.
LEGACY_BOT_SLUG = os.environ.get("LEGACY_BOT", next(iter(BOTS)))
LEGACY_PURPOSE = "Gmail password"


def canonical_bot(bot):
    if not bot:
        return None
    return BOT_ALIASES.get(str(bot).strip().lower())


def _bot_dir(bot):
    return os.path.join(BASE_DIR, bot)


def _password_file(bot):
    return os.path.join(_bot_dir(bot), "password.txt")


def _status_file(bot):
    return os.path.join(_bot_dir(bot), "status.json")


def new_token(bot, purpose):
    """Create a one-time token scoped to (bot, purpose). Returns the token
    string, or '' on failure. Used by the sender script (imported)."""
    bot = canonical_bot(bot)
    if not bot:
        return ""
    purpose = (purpose or DEFAULT_PURPOSES.get(bot, "Account password")).strip()
    token = secrets.token_hex(16)
    try:
        os.makedirs(TOKEN_DIR, exist_ok=True)
        os.chmod(TOKEN_DIR, 0o700)
        rec = {"bot": bot, "purpose": purpose,
               "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        path = os.path.join(TOKEN_DIR, token + ".json")
        with open(path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        os.chmod(path, 0o600)
        _request_create(token, bot, purpose)
        return token
    except Exception:
        return ""


def _request_path(token):
    return os.path.join(REQUEST_DIR, token.strip() + ".json")


def _request_create(token, bot, purpose):
    """Record a pending credential request for this token. Best-effort:
    a registry failure must never block token creation."""
    try:
        os.makedirs(REQUEST_DIR, exist_ok=True)
        os.chmod(REQUEST_DIR, 0o700)
        rec = {"bot": bot, "purpose": purpose, "created": _now(),
               "status": "pending", "filled_at": None, "filled_by": None,
               "site": None, "username": None}
        with open(_request_path(token), "w") as f:
            f.write(json.dumps(rec) + "\n")
        os.chmod(_request_path(token), 0o600)
    except Exception:
        pass


def _request_status(token):
    """'pending' | 'filled' | None (no entry — pre-registry or legacy token)."""
    try:
        with open(_request_path(token), "r") as f:
            rec = json.loads(f.read())
        return (rec.get("status") or "").strip() or None
    except Exception:
        return None


def _filled_requests_for_bot(bot):
    """Tokens of filled (unconsumed) requests for this bot. Empty list when
    none. Never raises. Used by the 409 guard in submit_credential: the
    per-bot password.txt is a single slot, so at most one outstanding
    filled request per bot is safe."""
    bot_c = canonical_bot(bot)
    out = []
    try:
        names = os.listdir(REQUEST_DIR)
    except Exception:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(REQUEST_DIR, name), "r") as f:
                rec = json.loads(f.read())
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if (rec.get("status") or "").strip() != "filled":
            continue
        if canonical_bot(rec.get("bot")) != bot_c:
            continue
        out.append(name[:-5])
    return out


def _request_mark_filled(token, user_id, site=None, username=None):
    """Mark the request filled after a successful save. Best-effort.
    When site/username are passed (Option B), record them on the entry
    so the secure-store fill worker can read them from the entry itself.
    A 2-argument call keeps working and writes no site/username keys.
    Also records the password file's mtime and a receipt id at submit
    time, so the fill worker can verify it is pairing the right files.
    Returns the receipt id, or None if the record could not be updated."""
    try:
        path = _request_path(token)
        with open(path, "r") as f:
            rec = json.loads(f.read())
        rec["status"] = "filled"
        rec["filled_at"] = _now()
        rec["filled_by"] = user_id
        if site is not None:
            rec["site"] = site.strip() if isinstance(site, str) else site
        if username is not None:
            rec["username"] = username.strip() if isinstance(username, str) else username
        receipt = secrets.token_hex(8)
        rec["receipt"] = receipt
        try:
            bot = canonical_bot(rec.get("bot"))
            if bot:
                rec["password_mtime"] = os.path.getmtime(_password_file(bot))
        except Exception:
            pass
        with open(path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        os.chmod(path, 0o600)
        return receipt
    except Exception:
        return None


def find_pending_request_token(bot, purpose, created):
    """Find the one-time setup token of the pending credential request matching (bot, purpose, created).
    Returns (token_or_None, error_or_None). error is None on exactly one match,
    "none" when no pending entry matches, "ambiguous" when more than one matches.
    Never returns a token for a filled entry. Never raises.
    Matching: canonical_bot(entry bot) == canonical_bot(bot), entry purpose == purpose (exact, after strip), entry created == created (exact, after strip).
    Scan REQUEST_DIR *.json files; skip unreadable/malformed entries. The token is the filename minus '.json'."""
    try:
        try:
            names = os.listdir(REQUEST_DIR)
        except Exception:
            names = []
        bot_c = canonical_bot(bot)
        purpose_s = purpose.strip() if isinstance(purpose, str) else ""
        created_s = created.strip() if isinstance(created, str) else ""
        matches = []
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(REQUEST_DIR, name), "r") as f:
                    rec = json.loads(f.read())
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if (rec.get("status") or "").strip() != "pending":
                continue
            if canonical_bot(rec.get("bot")) != bot_c:
                continue
            if (rec.get("purpose") or "").strip() != purpose_s:
                continue
            if (rec.get("created") or "").strip() != created_s:
                continue
            matches.append(name[:-5])
        if len(matches) == 0:
            return None, "none"
        if len(matches) > 1:
            return None, "ambiguous"
        return matches[0], None
    except Exception:
        return None, "none"


def list_pending_requests():
    """Pending credential requests for the control panel: a list of
    {bot, purpose, created}. Never returns a token value or a secret.
    Missing/malformed entries are skipped."""
    out = []
    try:
        names = os.listdir(REQUEST_DIR)
    except Exception:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(REQUEST_DIR, name), "r") as f:
                rec = json.loads(f.read())
            if (rec.get("status") or "") != "pending":
                continue
            bot = canonical_bot(rec.get("bot", ""))
            purpose = (rec.get("purpose") or "").strip()
            created = (rec.get("created") or "").strip()
            if bot and purpose:
                out.append({"bot": bot, "purpose": purpose, "created": created})
        except Exception:
            continue
    out.sort(key=lambda r: r.get("created", ""))
    return out


def _token_record(setup):
    """Look up a one-time token. Returns (bot, purpose, legacy) where
    legacy=True means the old global form-token matched."""
    if not setup:
        return None, None, False
    setup = setup.strip()
    if "/" in setup or "\\" in setup or setup in (".", ".."):
        return None, None, False
    try:
        with open(os.path.join(TOKEN_DIR, setup + ".json"), "r") as f:
            rec = json.loads(f.read())
        bot = canonical_bot(rec.get("bot", ""))
        purpose = (rec.get("purpose") or "").strip()
        # SECURITY (F5): one-time tokens expire. A record whose `created`
        # parses and is older than TOKEN_TTL_S is dead, even though the
        # file is still on disk.
        age = _token_age_seconds(rec.get("created"))
        if age is not None and age > TOKEN_TTL_S:
            return None, None, False
        if bot and purpose:
            return bot, purpose, False
    except Exception:
        pass
    # Legacy fallback: the old global form-token.
    try:
        with open(LEGACY_TOKEN_FILE, "r") as f:
            legacy_token = f.read().strip()
        if legacy_token and legacy_token == setup:
            return LEGACY_BOT_SLUG, LEGACY_PURPOSE, True
    except Exception:
        pass
    return None, None, False


def _read_bot_token(bot):
    """Read the Telegram bot token for a bot id. Returns '' if unknown."""
    bot = canonical_bot(bot)
    if not bot:
        return ""
    kind, path = BOT_TOKEN_SOURCES[bot]
    try:
        if kind == "env":
            with open(path, "r") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("TELEGRAM_BOT_TOKEN="):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        else:  # botsjson
            with open(path, "r") as f:
                data = json.loads(f.read())
            return (data.get(bot, {}) or {}).get("token", "") or ""
    except Exception:
        pass
    return ""


def _write_status(bot, obj):
    try:
        os.makedirs(_bot_dir(bot), exist_ok=True)
        os.chmod(_bot_dir(bot), 0o700)
        with open(_status_file(bot), "w") as f:
            f.write(json.dumps(obj, indent=2) + "\n")
        os.chmod(_status_file(bot), 0o600)
    except Exception:
        pass


def _read_status(bot):
    try:
        with open(_status_file(bot), "r") as f:
            return json.loads(f.read())
    except Exception:
        return {"status": "waiting"}


def _now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _token_age_seconds(created):
    """Age in seconds of a token `created` stamp, or None if unparseable.

    Accepts the strftime format new_token writes ("%Y-%m-%dT%H:%M:%SZ")
    and ISO-8601. Unparseable -> None (caller treats as valid: legacy
    compat, fail-open only for records no current writer produces).
    """
    if not created or not isinstance(created, str):
        return None
    from datetime import datetime, timezone
    text = created.strip()
    stamp = None
    try:
        stamp = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - stamp).total_seconds()


def _validate_init_data(init_data, bot_token):
    """Validate Telegram Web App initData. Returns (ok, user_id, error)."""
    if not init_data or not bot_token:
        return False, None, "missing initData"
    try:
        params = urllib.parse.parse_qs(init_data, keep_blank_values=True)
    except Exception:
        return False, None, "bad initData"
    recv_hash = params.get("hash", [""])[0]
    if not recv_hash:
        return False, None, "missing hash"
    pairs = []
    for key in sorted(params.keys()):
        if key == "hash":
            continue
        pairs.append("%s=%s" % (key, params[key][0]))
    data_check_string = "\n".join(pairs)
    # Telegram WebApp spec: secret = HMAC-SHA256(key="WebAppData", msg=token).
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv_hash):
        return False, None, "bad initData signature"
    try:
        auth_date = int(params.get("auth_date", ["0"])[0])
    except Exception:
        return False, None, "bad auth_date"
    if abs(int(time.time()) - auth_date) > MAX_AUTH_AGE_S:
        return False, None, "initData expired"
    try:
        user = json.loads(params.get("user", ["{}"])[0])
        user_id = int(user.get("id", 0))
    except Exception:
        return False, None, "bad user"
    if user_id != ALLOWED_USER_ID:
        return False, None, "wrong user"
    return True, user_id, ""


def _form_html(bot, purpose, token):
    bot_esc = html_lib.escape(bot)
    purpose_esc = html_lib.escape(purpose)
    return """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Secure password &mdash; __BOT__</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
body{font-family:sans-serif;max-width:520px;margin:32px auto;padding:0 16px;
  background:var(--tg-theme-bg-color,#fff);color:var(--tg-theme-text-color,#222)}
input{width:100%;padding:12px;font-size:16px;margin:8px 0;box-sizing:border-box;
  background:var(--tg-theme-secondary-bg-color,#f4f4f4);color:var(--tg-theme-text-color,#222);
  border:1px solid var(--tg-theme-hint-color,#999);border-radius:6px}
button{padding:12px 20px;font-size:16px;background:var(--tg-theme-button-color,#0b6efa);
  color:var(--tg-theme-button-text-color,#fff);border:0;border-radius:6px;width:100%}
.note{color:var(--tg-theme-hint-color,#555);font-size:14px}
#msg{margin-top:12px;font-size:15px}
</style></head>
<body>
<h2>Secure password &mdash; __BOT__</h2>
<p class="note">Enter the site, username and password for __PURPOSE__.
They are sent once over HTTPS to the server and saved
there only. They are never shown to anyone and never leave the server.</p>
<label for="site">Site / URL</label>
<input id="site" type="text" autocomplete="off" required>
<label for="username">Username</label>
<input id="username" type="text" autocomplete="username" required>
<label for="pw">__PURPOSE__</label>
<input id="pw" type="password" autocomplete="current-password" required>
<button id="go" type="button">Submit securely</button>
<p id="msg" class="note"></p>
<script>
(function(){
  var tg = window.Telegram && window.Telegram.WebApp;
  if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
  var msg = document.getElementById('msg');
  document.getElementById('go').addEventListener('click', function(){
    var site = document.getElementById('site').value.trim();
    var username = document.getElementById('username').value.trim();
    var pw = document.getElementById('pw').value;
    if (!site) { msg.textContent = 'Please enter the site / URL.'; return; }
    if (!username) { msg.textContent = 'Please enter the username.'; return; }
    if (!pw) { msg.textContent = 'Please enter the password.'; return; }
    msg.textContent = 'Sending...';
    var initData = (tg && tg.initData) ? tg.initData : '';
    fetch('/tg-secure-submit', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({setup_token: '__TOKEN__', bot: '__BOT__', site: site, username: username, password: pw, initData: initData})
    }).then(function(r){ return r.json().then(function(j){ return {ok: r.ok, j: j}; }); })
    .then(function(res){
      if (res.ok && res.j && res.j.status === 'ok') {
        msg.textContent = 'Saved securely. You can close this.';
        document.getElementById('site').value = '';
        document.getElementById('username').value = '';
        document.getElementById('pw').value = '';
        if (tg) { setTimeout(function(){ try { tg.close(); } catch (e) {} }, 800); }
      } else {
        msg.textContent = 'Failed: ' + ((res.j && res.j.error) || ('HTTP ' + res.status));
      }
    }).catch(function(e){ msg.textContent = 'Network error: ' + e; });
  });
})();
</script>
</body></html>""".replace("__BOT__", bot_esc).replace("__PURPOSE__", purpose_esc).replace("__TOKEN__", token)


async def _send(send, status, body, ctype="text/html"):
    if isinstance(body, str):
        body = body.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", ctype.encode()),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _read_body(receive):
    """Read the full request body, or None if it exceeds MAX_BODY_BYTES.

    SECURITY (F4): this used to accumulate unboundedly, so one huge POST
    could OOM the server. Callers send 413 when this returns None.
    """
    raw = b""
    total = 0
    while True:
        msg = await receive()
        if msg["type"] != "http.request":
            break
        chunk = msg.get("body", b"") or b""
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return None
        raw += chunk
        if not msg.get("more_body", False):
            break
    return raw


def _invalidate_token(setup, legacy):
    try:
        if legacy:
            os.remove(LEGACY_TOKEN_FILE)
        else:
            os.remove(os.path.join(TOKEN_DIR, setup.strip() + ".json"))
    except Exception:
        pass


_SUBMIT_LOCKS = {}
_SUBMIT_LOCKS_GUARD = threading.Lock()


def _submit_lock(bot):
    with _SUBMIT_LOCKS_GUARD:
        return _SUBMIT_LOCKS.setdefault(bot, threading.Lock())


def submit_credential(setup, bot, purpose, legacy, site, username, password, user_id):
    # Round 3: serialize per bot + atomic O_EXCL claim file. The old
    # check-then-write raced: two concurrent submits both passed the
    # 409 guard and the second overwrote password.txt before the fill
    # worker stored the first.
    with _submit_lock(bot):
        return _submit_credential_locked(
            setup, bot, purpose, legacy, site, username, password, user_id)


def _submit_credential_locked(setup, bot, purpose, legacy, site, username, password, user_id):
    """Save one credential submission. Returns (http_status, payload_dict).
    Never raises. The password is never logged.
    payload is {"status": "ok"} on success, else {"status": "error", "error": ..., "message": ...}."""
    try:
        if not legacy and _request_status(setup) == "filled":
            return (409, {"status": "error", "error": "nothing to fill", "message": "Nothing to fill: this credential request was already filled. Ask the bot to request it again if you still need to enter it."})
        # 409 guard (2026-11-30 secure-store wiring): refuse when another
        # filled, unconsumed request already exists for this bot. The
        # per-bot password.txt is a single slot — a second submit would
        # overwrite the first password before the fill worker stores it.
        # Applies to legacy submits too: they write the same file.
        if _filled_requests_for_bot(bot):
            return (409, {"status": "error", "error": "previous credential not yet stored", "message": "A previous credential for this bot has not been stored yet. Ask the bot to store it first, then request a new link."})
        claim_path = os.path.join(_bot_dir(bot), ".submit-claim")
        try:
            os.makedirs(_bot_dir(bot), exist_ok=True)
            os.chmod(_bot_dir(bot), 0o700)
            try:
                fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            except FileExistsError:
                # Stale claim from a crashed submit (>10 min) may be taken.
                try:
                    stale = time.time() - os.path.getmtime(claim_path) > 600
                except OSError:
                    stale = False
                # Claim from a completed submit whose credential was
                # already consumed (no filled request, slot empty) is
                # not a blocker.
                if not _filled_requests_for_bot(bot) and not os.path.exists(_password_file(bot)):
                    stale = True
                if not stale:
                    return (409, {"status": "error", "error": "previous credential not yet stored", "message": "A previous credential for this bot has not been stored yet. Ask the bot to store it first, then request a new link."})
                os.remove(claim_path)
                fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            with open(_password_file(bot), "w") as f:
                f.write(password + "\n")
            os.chmod(_password_file(bot), 0o600)
            if bot == LEGACY_BOT_SLUG:
                with open(LEGACY_PASSWORD_FILE, "w") as f:
                    f.write(password + "\n")
                os.chmod(LEGACY_PASSWORD_FILE, 0o600)
        except OSError:
            return (500, {"status": "error", "error": "save failed"})
        password = None
        receipt = None
        if not legacy:
            receipt = _request_mark_filled(setup, user_id, site, username)
        _invalidate_token(setup, legacy)
        status_obj = {"status": "done", "at": _now(), "user_id": user_id,
                      "bot": bot, "purpose": purpose}
        _write_status(bot, status_obj)
        if bot == LEGACY_BOT_SLUG:
            try:
                with open(LEGACY_STATUS_FILE, "w") as f:
                    f.write(json.dumps(status_obj, indent=2) + "\n")
                os.chmod(LEGACY_STATUS_FILE, 0o600)
            except Exception:
                pass
        return (200, {"status": "ok", "receipt": receipt} if receipt else {"status": "ok"})
    except Exception:
        return (500, {"status": "error", "error": "save failed"})


async def handle_tg_secure(scope, receive, send):
    """Return True if this request was handled (caller should return)."""
    path = scope.get("path", "")
    method = scope.get("method", "")
    qs = urllib.parse.parse_qs(scope.get("query_string", b"").decode(errors="replace"))
    # NOTE (2026-11-18 401 fix): no early-return when no tokens exist --
    # same bug as tg_approve_form: a second submit on a consumed token
    # fell through to the middleware Bearer check and got a confusing 401.
    # A consumed/unknown token now reaches _token_record below and gets
    # the handler's own 403 "invalid or expired link".

    if method == "GET" and path == "/tg-secure":
        setup = qs.get("setup", [""])[0]
        bot, purpose, legacy = _token_record(setup)
        if not bot:
            await _send(send, 403, "<p>Invalid or expired link.</p>")
            return True
        html = _form_html(bot, purpose, setup)
        await _send(send, 200, html)
        return True

    if method == "GET" and path == "/tg-secure-status":
        setup = qs.get("setup", [""])[0]
        bot, purpose, legacy = _token_record(setup)
        if not bot:
            await _send(send, 403, json.dumps({"status": "forbidden"}), "application/json")
            return True
        if legacy:
            try:
                with open(LEGACY_STATUS_FILE, "r") as f:
                    status = json.loads(f.read())
            except Exception:
                status = {"status": "waiting"}
        else:
            status = _read_status(bot)
        await _send(send, 200, json.dumps(status), "application/json")
        return True

    if method == "POST" and path == "/tg-secure-submit":
        raw = await _read_body(receive)
        if raw is None:
            await _send(send, 413, json.dumps({"status": "error", "error": "body too large"}), "application/json")
            return True
        data = {}
        ctype = ""
        for k, v in scope.get("headers", []):
            if k.decode(errors="replace").lower() == "content-type":
                ctype = v.decode(errors="replace")
        try:
            if "application/json" in ctype:
                data = json.loads(raw.decode(errors="replace") or "{}")
            else:
                form = urllib.parse.parse_qs(raw.decode(errors="replace"))
                data = {k: v[0] for k, v in form.items()}
        except Exception:
            await _send(send, 400, json.dumps({"status": "error", "error": "bad request"}), "application/json")
            return True
        setup = data.get("setup_token", "")
        # Authoritative bot/purpose come from the token record, never from
        # the client-sent bot field.
        bot, purpose, legacy = _token_record(setup)
        if not bot:
            await _send(send, 403, json.dumps({"status": "error", "error": "invalid or expired link"}), "application/json")
            return True
        password = data.get("password", "")
        if not password:
            await _send(send, 400, json.dumps({"status": "error", "error": "no password received"}), "application/json")
            return True
        site_raw = data.get("site")
        site = site_raw.strip() if isinstance(site_raw, str) else ""
        if not site:
            await _send(send, 400, json.dumps({"status": "error", "error": "no site received"}), "application/json")
            return True
        username_raw = data.get("username")
        username = username_raw.strip() if isinstance(username_raw, str) else ""
        if not username:
            await _send(send, 400, json.dumps({"status": "error", "error": "no username received"}), "application/json")
            return True
        ok, user_id, err = _validate_init_data(data.get("initData", ""), _read_bot_token(bot))
        if not ok:
            await _send(send, 403, json.dumps({"status": "error", "error": err}), "application/json")
            return True
        status, payload = submit_credential(setup, bot, purpose, legacy, site, username, password, user_id)
        await _send(send, status, json.dumps(payload), "application/json")
        return True

    return False