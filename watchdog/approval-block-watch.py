#!/usr/bin/env python3
"""Approval-block watchdog.

Checks every bot's Muse shim for a pending approval. A pending approval
blocks that bot's Muse from answering ANY new messages, so a bot can go
silent for hours while the owner has no idea why. When a bot is blocked,
this sends the owner a DM from the watchdog bot explaining the block,
plus a fresh one-time Web App approval button (from that bot) so the
owner can push it through.

Runs every 5 min via systemd timer approval-block-watch.timer.
Re-notifies every 15 min while the same approval is still pending
(so a missed/tapped-expired button does not leave the bot blocked
silently). Clears the record when the approval is gone.

State: the file named by APPROVAL_BLOCK_STATE_FILE (0600)

Throttle (2026-12-01 fix): a failed approval read (timeout, shim down)
must NEVER clear the throttle record — only N consecutive clean
"no approval" reads do (CLEAR_STREAK_TO_FORGET = 3). Previously
get_pending_approval() returned None on any exception and main() deleted
the record on None, so one 10 s timeout wiped the 15-min throttle and
the next run re-notified (~10-min storm cadence instead of 15-min).

Always-allow (2026-12-01): when the owner has said Always for an approval
type, the watch auto-decides it instead of DMing the owner again — a stored
always-allow is honoured here first (see shim_decide.maybe_auto_approve).
It drains up to MAX_AUTO_PER_RUN tasks per run (each decide consumes
one queued task) and sends at most ONE summary DM per queue (tracked by
approval signature in the state file), so a long queue does not spam
the owner. A task that is not in the store, or that gained a new permission,
still notifies exactly as before.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

SHIM_DECIDE_DIR = os.environ.get("SHIM_DECIDE_DIR")
if SHIM_DECIDE_DIR:
    sys.path.insert(0, SHIM_DECIDE_DIR)
try:
    import shim_decide
except Exception:  # pragma: no cover - auto-approve simply stays off
    shim_decide = None

# Bots to watch: the canonical registry (mcp/bots.example.json) via
# BOTS_JSON / BOTS_JSON_FILE, normalized by mcp/bots_registry.py. This
# watchdog's legacy {"<bot-id>": {"port": ..., "name": ...}} shape still
# parses. bots_registry is found via SHIM_DECIDE_DIR (the same dir the
# installer copies shim_decide.py to), MCP_DIR, or ../mcp in a checkout;
# without it, a minimal legacy parse keeps the watch running.
# Defaults to a single example bot.
for _cand in (os.environ.get("MCP_DIR"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "mcp")):
    if _cand and _cand not in sys.path:
        sys.path.insert(0, _cand)
try:
    import bots_registry
    BOTS = bots_registry.load_bots(
        default={"example-bot": {"port": 8791, "name": "Bot"}})
except Exception:  # pragma: no cover - standalone copy, legacy parse
    try:
        _raw = json.loads(os.environ.get("BOTS_JSON") or "{}")
    except Exception:
        _raw = None
    BOTS = {}
    if isinstance(_raw, dict):
        for _slug, _entry in _raw.items():
            if str(_slug).startswith("_") or not isinstance(_entry, dict):
                continue
            _port = _entry.get("shim_port") or _entry.get("port")
            BOTS[_slug] = {
                "shim_port": _port, "port": _port,
                "display_name": _entry.get("display_name")
                or _entry.get("name") or _slug,
                "name": _entry.get("display_name")
                or _entry.get("name") or _slug,
            }
    if not BOTS:
        BOTS = {"example-bot": {"port": 8791, "name": "Bot",
                                "shim_port": 8791,
                                "display_name": "Bot"}}

STATE_FILE = os.environ.get(
    "APPROVAL_BLOCK_STATE_FILE", "approval-block-state.json")
SEND_APPROVE = os.environ.get("SEND_APPROVE_SCRIPT")  # no default: no button without it
BOT_TOKEN_FILE = os.environ.get("BOT_TOKEN_FILE")  # no default: no DM without it
OWNER_CHAT_ID = os.environ.get("OWNER_CHAT_ID")  # required; no default
RENOTIFY_SECS = 15 * 60  # re-notify every 15 min while still pending
MAX_AUTO_PER_RUN = 5  # cap on auto-decided tasks per bot per run
CLEAR_STREAK_TO_FORGET = 3  # consecutive clean 'no approval' reads
# before a throttle record is deleted (a single flapping read must not
# wipe the 15-min re-notify throttle)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def fetch_approval_details(port):
    """Probed approval content (title + details) for one bot, or "".

    The decide probe's button list may hide the permission rows (2026-12-01:
    the merged driver stopped reporting the stack row, so
    the 409 detail parsed to cores=[] and the stored always-allow
    could not match). The details probe reads the revealed dialog /
    stack text, which may still carry the rows — pass it to
    maybe_auto_approve as extra labels. Best-effort, never raises;
    a failed probe just means the match judges on the button list
    alone, exactly as before.
    """
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d/v1/muse/approval-details" % port,
            timeout=40,
        ) as r:
            d = json.load(r)
        parts = []
        for key in ("title", "details"):
            v = (d or {}).get(key)
            if isinstance(v, str) and v.strip():
                parts.append(v.strip())
        return "\n".join(parts)
    except Exception:
        return ""


def probe_approval(port):
    """Tri-state approval read: ('pending', text), ('clear', None) or
    ('error', None). A read failure (timeout, shim down, bad JSON) is
    NOT 'clear' — callers must keep the throttle record on 'error'."""
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d/v1/muse/approval" % port, timeout=10
        ) as r:
            d = json.load(r)
        a = d.get("approval")
        if a and isinstance(a, str) and a.strip():
            return ("pending", a.strip())
        return ("clear", None)
    except Exception:
        return ("error", None)


def note_clear(state, key):
    """Record one clean 'no approval' read for a bot. Returns True if
    the throttle record may now be deleted (streak reached), else False.
    Mutates state in place; caller saves."""
    rec = state.get(key)
    if not rec:
        return True
    streak = rec.get("clear_streak", 0) + 1
    if streak >= CLEAR_STREAK_TO_FORGET:
        del state[key]
        return True
    rec["clear_streak"] = streak
    return False


def get_pending_approval(port):
    """Return the pending approval text for a shim, or None."""
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:%d/v1/muse/approval" % port, timeout=10
        ) as r:
            d = json.load(r)
        a = d.get("approval")
        if a and isinstance(a, str) and a.strip():
            return a.strip()
        return None
    except Exception:
        return None


def bot_token():
    if not BOT_TOKEN_FILE:
        print("BOT_TOKEN_FILE is not set; cannot read bot token",
              file=sys.stderr)
        return None
    with open(BOT_TOKEN_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith("TELEGRAM_BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
            if line.startswith("BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    # fallback: first non-empty line is the raw token
    with open(BOT_TOKEN_FILE) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                return line.strip('"').strip("'")
    return None


def send_owner_dm(text):
    if not OWNER_CHAT_ID:
        print("OWNER_CHAT_ID is not set; cannot send owner DM",
              file=sys.stderr)
        return False
    token = bot_token()
    if not token:
        print("no bot token", file=sys.stderr)
        return False
    body = json.dumps(
        {"chat_id": OWNER_CHAT_ID, "text": text}
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.load(r)
        return bool(d.get("ok"))
    except Exception as e:
        print("owner DM failed: %s" % e, file=sys.stderr)
        return False


def send_approve_button(bot, text):
    if not SEND_APPROVE:
        print("SEND_APPROVE_SCRIPT is not set; cannot send approve button",
              file=sys.stderr)
        return False
    try:
        r = subprocess.run(
            [SEND_APPROVE, bot, text],
            capture_output=True, text=True, timeout=60,
        )
        return r.returncode == 0
    except Exception as e:
        print("send-tg-approve failed: %s" % e, file=sys.stderr)
        return False


def main():
    state = load_state()
    now = int(time.time())
    changed = False

    for bot, info in BOTS.items():
        key = bot
        port = info.get("shim_port") or info.get("port")
        if not port:
            # Canonical registry entry without a shim: nothing to probe.
            # (The old port lookup crashed the whole run here.)
            print("%s has no shim_port in BOTS_JSON, skipping" % bot)
            continue
        status, approval = probe_approval(port)
        if status == "error":
            # Read failed (timeout / shim down): keep the throttle
            # record untouched — this is NOT 'no approval'. Skip the
            # bot this run; the next run re-reads.
            print("%s approval read failed, keeping throttle record"
                  % bot)
            continue
        if status == "clear":
            # Genuinely no approval — but only forget the record after
            # CLEAR_STREAK_TO_FORGET consecutive clean reads, so one
            # flapping read cannot wipe the throttle.
            if key in state:
                if note_clear(state, key):
                    changed = True
                else:
                    changed = True
            continue
        # Pending: a returning approval resets the clear streak.
        if key in state and state[key].get("clear_streak"):
            state[key]["clear_streak"] = 0
            changed = True

        # Always-allow auto-decide first: drain up to MAX_AUTO_PER_RUN
        # queued tasks for this bot. Each decide consumes one task; the
        # approval is re-read after each, so a queue that refills with
        # the same stored task keeps draining run by run without DMing.
        if shim_decide is not None:
            try:
                auto_n = 0
                auto_task = None
                auto_fail = None
                auto_fail_card = ""
                if shim_decide.has_always_records(bot):
                    # Details text for the match: the button list alone
                    # may hide the permission rows (see
                    # fetch_approval_details). One probe per bot per run.
                    extra_labels = fetch_approval_details(port)
                    for _ in range(MAX_AUTO_PER_RUN):
                        cur = get_pending_approval(port)
                        if cur is None:
                            break
                        decided, _k, _d, ainfo = shim_decide.maybe_auto_approve(
                            bot, cur,
                            lambda a, al: shim_decide.call_shim_decide(
                                "http://127.0.0.1:%d/v1/muse/decide"
                                % port, a, al, timeout=60),
                            extra_labels)
                        if not decided:
                            # A no-match mid-drain (seen live 2026-12-01
                            # 16:50: 2 tasks auto-approved, then the
                            # next head task did not match) may just be
                            # stale details: extra_labels was fetched
                            # once before the loop, and each decide
                            # consumes one task, so the head task — and
                            # its permission rows — can change under it.
                            # Re-fetch once and retry that card before
                            # giving up. A genuinely NEW permission
                            # still fails the subset rule on the retry
                            # and re-prompts, so this cannot broaden
                            # the match.
                            if (ainfo.get("reason") == "no-match"
                                    and not auto_fail):
                                extra_labels = fetch_approval_details(
                                    port)
                                decided, _k, _d, ainfo = shim_decide.maybe_auto_approve(
                                    bot, cur,
                                    lambda a, al: shim_decide.call_shim_decide(
                                        "http://127.0.0.1:%d/v1/muse/decide"
                                        % port, a, al, timeout=60),
                                    extra_labels)
                                if decided:
                                    auto_n += 1
                                    auto_task = ainfo.get("task") or auto_task
                                    continue
                            auto_fail = ainfo
                            auto_fail_card = (cur or "")[:80]
                            break
                        auto_n += 1
                        auto_task = ainfo.get("task") or auto_task
                if auto_fail and auto_fail.get("reason") == "no-match":
                    # A stall like the one on 2026-12-01 15:55 used to be
                    # silent here (no line at all before the blocked DM).
                    # Log what the current approval parsed to so the
                    # next mismatch is diagnosable from the journal.
                    # The parsed scope comes from the merged labels
                    # (button list + details text), so it may reflect
                    # the details fetched before the loop, not the card
                    # that actually failed — the card text is logged
                    # alongside it for that reason.
                    print("%s auto-approve no-match: card=%r tasks=%s cores=%s "
                          "records=%d" % (
                              bot, auto_fail_card,
                              auto_fail.get("parsed_tasks"),
                              auto_fail.get("parsed_cores"),
                              len(shim_decide.list_always(bot))))
                if auto_n:
                    print("%s auto-approved %d (always-allow) task=%s"
                          % (bot, auto_n, auto_task))
                    # One summary DM per queue (same approval signature):
                    # a long queue must not DM the owner every 5 minutes.
                    sig = shim_decide.approval_signature(approval)
                    rec0 = state.get(key, {})
                    if rec0.get("auto_dm_sig") != sig:
                        task_txt = (" for '%s'" % auto_task) if auto_task else ""
                        send_owner_dm(
                            "Auto-approved %d task(s)%s — you set always-allow, "
                            "so I handled them and didn't bug you."
                            % (auto_n, task_txt))
                        rec0["auto_dm_sig"] = sig
                    _st, approval = probe_approval(port)
                    if _st == "error":
                        # Could not re-read after auto-approving: keep
                        # the record, skip notify this run.
                        print("%s approval re-read failed after auto-approve, "
                              "keeping record" % bot)
                        continue
                    if approval is None:
                        if key in state:
                            note_clear(state, key)
                            changed = True
                        continue
                    # Still pending (cap hit, or a new task type): record
                    # the current text so the notify check below treats
                    # this as already handled for RENOTIFY_SECS.
                    short0 = approval.replace("\n", " ").strip()[:200]
                    state[key] = {
                        "digest": hashlib.sha256(
                            approval.encode("utf-8")).hexdigest()[:16],
                        "notified_at": now,
                        "approval": short0,
                        "auto_approved": auto_n,
                        "auto_dm_sig": rec0.get("auto_dm_sig"),
                    }
                    changed = True
            except Exception as e:
                print("auto-approve failed for %s: %s" % (bot, e),
                      file=sys.stderr)

        digest = hashlib.sha256(approval.encode("utf-8")).hexdigest()[:16]
        rec = state.get(key, {})
        last_digest = rec.get("digest")
        last_notified = rec.get("notified_at", 0)

        if last_digest == digest and (now - last_notified) < RENOTIFY_SECS:
            # Already notified about this exact approval recently.
            continue

        # Notify: DM explaining the block, then a fresh button.
        short = approval.replace("\n", " ").strip()
        if len(short) > 200:
            short = short[:200] + "..."
        dm = (
            "Heads up — %s is blocked and can't answer your messages "
            "until you decide on this approval:\n\n%s\n\n"
            "I'm sending the approval button next — tap Approve or Deny "
            "and it'll unblock." % (info.get("display_name") or info.get("name") or bot, short)
        )
        ok_dm = send_owner_dm(dm)
        ok_btn = send_approve_button(bot, approval)
        print(
            "%s blocked: dm=%s button=%s approval=%r"
            % (bot, ok_dm, ok_btn, short[:80])
        )
        state[key] = {"digest": digest, "notified_at": now, "approval": short[:200]}
        changed = True

    if changed:
        save_state(state)


if __name__ == "__main__":
    main()
