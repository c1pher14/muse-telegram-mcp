"""Production Secure Store fill worker — deployed on the server.

One run = one filled credential request, invoked by the owning bot's agent
only, never a polling daemon. Pairs a filled request record with its
on-disk password file, fills it into that bot's own Muse Secure Store via
the bot's muse-mcp shim (loopback HTTP, same driver.fillSecureStore the
MCP tool will call), and on verified success securely deletes the password
file and marks the request consumed.

Call path (per-bot account model): each bot has its own muse-mcp instance
with its own Chrome profile and shim port, configured in the shared
BOTS_JSON registry — the BOTS_JSON environment variable (an inline JSON
object) or the file named by BOTS_JSON_FILE, the same registry
tg_secure_form.py reads (see mcp/bots.example.json). The worker reads
that registry to find the owning instance and POSTs to
http://127.0.0.1:<port>/v1/muse/secure-store-fill. If the bot has no
muse-mcp instance (e.g. a bot configured without one) or the instance
has no fill endpoint,
the worker refuses — it never fills via another bot's account.

Safety rules enforced here:
- Never logs/returns the password, username, or site value (site appears
  only in the success notice as the lookup key, and is kept out of logs
  where avoidable).
- Refuses when >1 filled request exists for the same bot (single-slot
  password.txt cannot disambiguate).
- Refuses when the password file's mtime is older than the request's
  filled_at (stale file), or disagrees with the password_mtime recorded
  at submit time.
- Deletes the password only after the fill reports verified success.
- On fill failure, leaves everything in place for a human decision.

Usage (on the server, as the owning agent):
  python3 fill_secure_store_worker.py --bot example-bot
  python3 fill_secure_store_worker.py --token <token> [--bot example-bot]
  python3 fill_secure_store_worker.py --list
  python3 fill_secure_store_worker.py --dry-run [--bot example-bot]

Exit codes: 0 success (or clean listing), 1 refusal/failure, 2 usage error.
Only stdlib. Dummy values only in tests.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE_DIR = os.environ.get("TG_SECURE_DIR", "./tg-secure")
REQUEST_DIR = os.path.join(BASE_DIR, "requests")

# Test seam: env override used ONLY by the unit tests (temp dirs).
BASE_DIR = os.environ.get("FILL_WORKER_BASE_DIR", BASE_DIR)
REQUEST_DIR = os.path.join(BASE_DIR, "requests")


def _load_bots():
    """Load the bot registry from BOTS_JSON (an inline JSON string) or
    BOTS_JSON_FILE (path to a JSON file) — the same shared registry
    tg_secure_form.py reads (see mcp/bots.example.json).

    Returns {slug: {"display_name": ..., "shim_port": int, ...}}.
    With neither set (or on an unreadable value), returns {}: the worker
    knows no bots and refuses every fill. There is deliberately no
    example-bot default here — a fill must never go to a placeholder
    instance.
    """
    import bots_registry
    return bots_registry.load_bots()


# Bot registry (slug -> {"display_name", "shim_port", ...}), from
# BOTS_JSON / BOTS_JSON_FILE. Tests override this dict directly.
BOTS = _load_bots()

FILL_TIMEOUT_S = 120
HEALTH_TIMEOUT_S = 10


def _bot_dir(bot):
    return os.path.join(BASE_DIR, bot)


def _password_file(bot):
    return os.path.join(_bot_dir(bot), "password.txt")


def _request_path(token):
    return os.path.join(REQUEST_DIR, token + ".json")


def _read_request(token):
    try:
        with open(_request_path(token)) as f:
            rec = json.load(f)
        return rec if isinstance(rec, dict) else None
    except Exception:
        return None


def list_filled_requests(base_dir=None):
    """Return [{token, bot, purpose, created, filled_at, site, username}]."""
    if base_dir is None:
        base_dir = BASE_DIR
    req_dir = os.path.join(base_dir, "requests")
    out = []
    try:
        names = os.listdir(req_dir)
    except Exception:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(req_dir, name)) as f:
                rec = json.loads(f.read())
        except Exception:
            continue
        if (rec.get("status") or "") != "filled":
            continue
        out.append({
            "token": name[:-5],
            "bot": (rec.get("bot") or "").strip(),
            "purpose": (rec.get("purpose") or "").strip(),
            "created": (rec.get("created") or "").strip(),
            "filled_at": (rec.get("filled_at") or "").strip(),
            "site": (rec.get("site") or "").strip(),
            "username": (rec.get("username") or "").strip(),
        })
    out.sort(key=lambda r: r.get("filled_at", ""))
    return out


def shim_port_for_bot(bot):
    """Shim port of the bot's own muse-mcp instance, or None.

    Read from the shared BOTS_JSON registry (BOTS). No registry entry /
    no shim_port => the bot has no muse-mcp instance.
    """
    entry = BOTS.get(bot)
    if not isinstance(entry, dict):
        return None
    port = entry.get("shim_port")
    if isinstance(port, bool):
        return None
    try:
        port = int(port)
    except (TypeError, ValueError):
        return None
    return port if port > 0 else None


def _http_json(method, url, body=None, timeout=10):
    """Minimal stdlib JSON request. Returns (status, parsed_json_or_None)."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode(errors="replace")
            try:
                return resp.status, json.loads(raw or "{}")
            except Exception:
                return resp.status, None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        try:
            return exc.code, json.loads(raw or "{}")
        except Exception:
            return exc.code, None
    except Exception as exc:
        raise RuntimeError("request to %s failed: %s" % (url, exc))


def _shim_base(bot):
    port = shim_port_for_bot(bot)
    if port is None:
        return None
    return "http://127.0.0.1:%d" % port


def check_shim_ready(bot):
    """True if the bot's shim is up and its Muse session is logged in."""
    base = _shim_base(bot)
    if base is None:
        return False, "no muse-mcp instance for bot %r (no fill tool)" % bot
    try:
        status, payload = _http_json("GET", base + "/v1/health",
                                     timeout=HEALTH_TIMEOUT_S)
    except Exception as exc:
        return False, "shim unreachable for bot %r: %s" % (bot, exc)
    if status != 200 or not isinstance(payload, dict):
        return False, "shim unhealthy for bot %r (HTTP %s)" % (bot, status)
    if not payload.get("loggedIn"):
        return False, "Muse session not logged in for bot %r" % bot
    return True, ""


def fill_via_shim(bot, site, username, password):
    """Call the owning instance's secure-store fill endpoint.

    Returns True only on a verified {ok: true} response. Raises on
    transport errors; returns False on a non-ok response. The password is
    passed only in the loopback request body, never logged.
    """
    base = _shim_base(bot)
    if base is None:
        raise RuntimeError("no muse-mcp instance for bot %r" % bot)
    status, payload = _http_json(
        "POST", base + "/v1/muse/secure-store-fill",
        body={"site": site, "username": username, "password": password},
        timeout=FILL_TIMEOUT_S)
    if status == 404:
        raise RuntimeError("fill endpoint not available on bot %r's instance "
                           "(no fill tool)" % bot)
    if status != 200:
        err = ""
        if isinstance(payload, dict):
            err = str((payload.get("error") or {}).get("message", "") or
                      payload.get("error", ""))
        return False, "fill endpoint HTTP %s%s" % (status, (": " + err) if err else "")
    if not (isinstance(payload, dict) and payload.get("ok")):
        return False, "fill endpoint returned non-ok response"
    return True, ""


def _secure_delete(path):
    """Best-effort secure delete: overwrite then unlink. Returns True if gone."""
    try:
        size = os.path.getsize(path)
        with open(path, "r+b") as f:
            f.write(b"\x00" * size)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        pass
    try:
        os.remove(path)
    except Exception:
        return False
    return not os.path.exists(path)


def fill_one(token, fill_fn=None, base_dir=None):
    """Fill one filled request. Returns (ok, message).

    fill_fn(bot, site, username, password) -> (truthy, message) on success,
    or truthy alone. Defaults to the owning bot's shim endpoint. The
    password value is passed only to fill_fn, never logged or returned.
    """
    if base_dir is None:
        base_dir = BASE_DIR
    rec = _read_request(token)
    if rec is None:
        return False, "request not found"
    if (rec.get("status") or "") != "filled":
        return False, "request is not filled"
    bot = (rec.get("bot") or "").strip()
    site = (rec.get("site") or "").strip()
    username = (rec.get("username") or "").strip()
    filled_at = (rec.get("filled_at") or "").strip()
    if not bot or not site or not username:
        return False, "request is missing bot/site/username"

    # Guard: ambiguous single-slot password file.
    same_bot = [r for r in list_filled_requests(base_dir) if r["bot"] == bot]
    if len(same_bot) > 1:
        return False, "ambiguous: %d filled requests for bot" % len(same_bot)

    pw_path = os.path.join(base_dir, bot, "password.txt")
    try:
        pw_mtime = os.path.getmtime(pw_path)
    except Exception:
        return False, "password file missing"
    # Guard: stale password file (written before this request was filled).
    try:
        from datetime import datetime
        filled_ts = datetime.fromisoformat(filled_at).timestamp()
        if pw_mtime < filled_ts - 1:
            return False, "password file is older than the filled request"
    except Exception:
        pass
    # Guard: recorded mtime (written at submit time) must match the file.
    recorded = rec.get("password_mtime")
    if isinstance(recorded, (int, float)) and abs(pw_mtime - recorded) > 2:
        return False, "password file mtime does not match the submit receipt"
    try:
        with open(pw_path) as f:
            password = f.read().strip("\n")
    except Exception:
        return False, "password file unreadable"
    if not password:
        return False, "password file empty"

    # Guard (production path only): the owning instance must exist and be
    # logged in. An injected fill_fn (tests) owns its own transport, so the
    # readiness check is skipped for it.
    if fill_fn is None:
        fill_fn = fill_via_shim
        ready, why = check_shim_ready(bot)
        if not ready:
            return False, why

    try:
        result = fill_fn(bot, site, username, password)
    except Exception as exc:
        return False, "fill failed: %s" % exc
    finally:
        password = None  # drop the reference as soon as the fill returns
    if isinstance(result, tuple):
        ok, fail_msg = bool(result[0]), (result[1] if len(result) > 1 else "")
    else:
        ok, fail_msg = bool(result), ""
    if not ok:
        return False, "fill reported failure; credential left in place" + \
            ((": " + fail_msg) if fail_msg else "")

    if not _secure_delete(pw_path):
        return False, "fill succeeded but password file could not be deleted"
    try:
        rec["status"] = "consumed"
        req_path = os.path.join(base_dir, "requests", token + ".json")
        with open(req_path, "w") as f:
            f.write(json.dumps(rec) + "\n")
        os.chmod(req_path, 0o600)
    except Exception:
        return False, "fill succeeded but request could not be marked consumed"
    return True, "stored and on-disk copy deleted"


def resolve_token(token=None, bot=None):
    """Resolve (token, error). With a token, verify it exists and matches
    --bot if given. With only --bot, require exactly one filled request
    for that bot."""
    if token:
        rec = _read_request(token)
        if rec is None:
            return None, "request not found"
        if bot and (rec.get("bot") or "").strip() != bot:
            return None, "request belongs to bot %r, not %r" % (
                (rec.get("bot") or "").strip(), bot)
        return token, ""
    if bot:
        filled = [r for r in list_filled_requests() if r["bot"] == bot]
        if not filled:
            return None, "no filled requests for bot %r" % bot
        if len(filled) > 1:
            return None, "ambiguous: %d filled requests for bot %r; pass --token" % (
                len(filled), bot)
        return filled[0]["token"], ""
    return None, "pass --token or --bot"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Fill one Secure Store credential request (owning bot only).")
    parser.add_argument("--token", help="one-time request token to fill")
    parser.add_argument("--bot", help="bot that owns the request")
    parser.add_argument("--list", action="store_true",
                        help="list filled (unconsumed) requests and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be filled; touch nothing")
    args = parser.parse_args(argv)

    if args.list or args.dry_run:
        filled = list_filled_requests()
        if args.bot:
            filled = [r for r in filled if r["bot"] == args.bot]
        if not filled:
            print("no filled requests")
        for r in filled:
            # Never print site/username values in list output.
            print("%s bot=%s purpose=%s filled_at=%s" % (
                r["token"], r["bot"], r["purpose"], r["filled_at"]))
        if args.dry_run and filled:
            print("dry-run: %d filled request(s) would be filled, one per run; "
                  "nothing touched" % len(filled))
        return 0

    token, err = resolve_token(args.token, args.bot)
    if token is None:
        print("refused: %s" % err, file=sys.stderr)
        return 2
    ok, msg = fill_one(token)
    if ok:
        print("ok: %s" % msg)
        return 0
    print("refused/failed: %s" % msg, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
