#!/usr/bin/env python3
"""Server-side intake + Telegram-daemon silence watcher (Issues 5/10, P1 latency build 2026-12-01).

The bots' NATS intake depends on a per-bot SSH ControlMaster that can
die (server replacement, socket loss). When it dies the hook silently falls
back to the A2A list, and nobody notices until messages go unanswered.
The Telegram daemons (systemd services, one per bot) can go silent the
same way: a hung getUpdates loop or a dead service leaves DMs unanswered
with no error trail - the exact Issue 3/4/5 pattern, transposed from the
old hook scheduler to the daemon. This watcher runs on the server
every 5 minutes and alerts the overseer AND the affected bot when
any intake looks silent:

  NATS consumer signals (per bot):
  - num_pending > 0 on the bot's consumer for >10 minutes (messages are
    arriving for that bot but its consumer is not pulling them), or
  - the bot's nats_fetch pending file is non-empty and older than 15 min
    (messages were returned to the hook but never acked).
  - NATS fallback marker: <bot>-nats-fallback.json exists with first_seen
    >10 min ago (the intake script's NATS fetch keeps failing and it is
    running on the A2A-list fallback). The marker is written by
    a2a-intake-nats.sh / a2a-intake.sh on fetch failure and cleared on
    the next successful NATS fetch.

  Telegram daemon signals (per bot):
  - <bots-dir>/<bot>/status.json last_poll_at older than 5 min
    (the daemon long-polls every 30s; 5 min is 10 missed polls), or
    last_poll_ok false, or the status file missing, or
  - `systemctl is-active telegram-daemon@<svc>` is not active.

Alerts go via signed A2A (task <signal>-<bot> to the overseer,
<signal>-<bot>-self to the affected bot), throttled to one per bot per
signal per 60 minutes. Alert text carries the gap data (pending message
ids + ages, last poll age, service state, fallback count + last error)
so the recipient can act without a second round of questions. State
lives in the file named by INTAKE_SILENCE_STATE_FILE.
Logs to stdout (systemd journal for intake-silence-watch.service).

Repo copy: watchdog/intake-silence-watch.py (service + timer alongside
it), run by intake-silence-watch.timer every 5 min.

Configuration is by environment (see the config block below): NATS_URL,
A2A_URL, BOTS_JSON, the A2A client/key/secret paths, and the base dirs
for state, pending files and per-bot status files. No server address,
bot list or filesystem path is hardcoded.

Usage: intake-silence-watch.py [--dry-run]  (dry-run prints, sends nothing)
"""
import asyncio
import json
import os


def _load_nats_env_file():
    """Load NATS_* settings from the file named by NATS_ENV_FILE.

    Optional authoritative env file (auth/TLS, mode 0600) so a service
    unit does not need the values inline. No-op when NATS_ENV_FILE is
    unset or unreadable; existing behavior is unchanged then.
    """
    path = os.environ.get("NATS_ENV_FILE")
    if not path:
        return
    try:
        with open(path) as fh:
            text = fh.read()
    except Exception:
        return
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            if key.startswith("NATS_") or key == "BOT_NAME":
                os.environ[key] = value
    if "NATS_CA_FILE" not in text:
        os.environ.pop("NATS_CA_FILE", None)


_load_nats_env_file()
import ssl
import subprocess
import sys
import time

import nats

NATS_URL = os.environ.get("NATS_URL")  # required; no default


def nats_connect_kwargs():
    """NATS auth/TLS from env, defaulting to unauthenticated."""
    kwargs = {"connect_timeout": 10}
    user = os.environ.get("NATS_USER")
    password = os.environ.get("NATS_PASSWORD")
    ca_file = os.environ.get("NATS_CA_FILE")
    if user:
        kwargs["user"] = user
    if password:
        kwargs["password"] = password
    if ca_file:
        kwargs["tls"] = ssl.create_default_context(cafile=ca_file)
    return kwargs


STREAM = os.environ.get("NATS_STREAM", "fleet")
# Bots to watch: slugs from the canonical registry (mcp/bots.example.json)
# via BOTS_JSON / BOTS_JSON_FILE, normalized by mcp/bots_registry.py
# (found via MCP_DIR / SHIM_DECIDE_DIR, or ../mcp in a checkout). This
# watchdog's legacy bare list ["<bot-id>", ...] still parses, as do the
# other legacy shapes. Defaults to one example bot.
for _cand in (os.environ.get("MCP_DIR"),
              os.environ.get("SHIM_DECIDE_DIR"),
              os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "mcp")):
    if _cand and _cand not in sys.path:
        sys.path.insert(0, _cand)
try:
    import bots_registry
    BOTS = list(bots_registry.load_bots(default=["example-bot"]))
except Exception:  # pragma: no cover - standalone copy, legacy parse
    try:
        _raw = json.loads(os.environ.get("BOTS_JSON") or '["example-bot"]')
    except Exception:
        _raw = ["example-bot"]
    if isinstance(_raw, dict):
        _inner = _raw.get("bots")
        if isinstance(_inner, (dict, list)) and not [
                k for k in _raw
                if k != "bots" and not str(k).startswith("_")]:
            _raw = _inner
    if isinstance(_raw, dict):
        BOTS = [k for k in _raw if not str(k).startswith("_")]
    elif isinstance(_raw, list):
        BOTS = [b for b in _raw if isinstance(b, str) and b.strip()]
    else:
        BOTS = []
    if not BOTS:
        BOTS = ["example-bot"]
# Bots whose authoritative intake is HTTPS push, not NATS (comma list
# in PUSH_INTAKE_BOTS): their stale NATS consumers climbing num_pending
# is expected, not silence, so NATS signals are skipped for them; the
# Telegram daemon check still runs.
PUSH_INTAKE_BOTS = {
    b.strip() for b in os.environ.get("PUSH_INTAKE_BOTS", "").split(",")
    if b.strip()}
# Optional NATS membership list (one bot id per line, A2A_NATS_ENABLED):
# a listed bot fetches from NATS, any other bot is on push/list intake.
NATS_ENABLED_FILE = os.environ.get("A2A_NATS_ENABLED")
STATE_FILE = os.environ.get(
    "INTAKE_SILENCE_STATE_FILE", "intake-silence-watch.json")
PENDING_DIR = os.environ.get(
    "INTAKE_SILENCE_PENDING_DIR", "intake-silence-state")
PENDING_STALE_SECONDS = 15 * 60
NUM_PENDING_STALE_SECONDS = 10 * 60
FALLBACK_STALE_SECONDS = 10 * 60
DAEMON_POLL_STALE_SECONDS = 5 * 60
DAEMON_POLL_NOT_OK_STALE_SECONDS = 10 * 60
ALERT_COOLDOWN_SECONDS = 60 * 60
CLIENT = os.environ.get("A2A_CLIENT")  # required; no default
KEY_FILE = os.environ.get("A2A_KEY_FILE")  # required; no default
SECRET_FILE = os.environ.get("A2A_SECRET_FILE")  # required; no default
A2A_URL = os.environ.get("A2A_URL")  # required; no default
OVERSEER_ID = os.environ.get("OVERSEER_ID", "overseer")
SENDER_ID = os.environ.get("A2A_SENDER_ID", "intake-silence-watch")

# Telegram daemon per bot: (systemd service, status.json path).
# Status files live under BOTS_STATUS_DIR/<bot>/status.json.
BOTS_STATUS_DIR = os.environ.get("BOTS_STATUS_DIR", "bots")
DAEMONS = {
    bot: ("telegram-daemon@%s" % bot,
          os.path.join(BOTS_STATUS_DIR, bot, "status.json"))
    for bot in BOTS
}


def log(*args):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}]", *args, flush=True)


def load_state():
    try:
        with open(STATE_FILE) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_FILE)


def load_nats_enabled_bots():
    """Bot ids listed in the A2A_NATS_ENABLED file, or None.

    None means no membership file is configured, so membership is
    unknown and a missing consumer stays a silence signal (the
    pre-membership behavior). A configured but empty/missing file
    means nobody is on NATS.
    """
    if not NATS_ENABLED_FILE:
        return None
    try:
        with open(NATS_ENABLED_FILE) as fh:
            return {line.strip() for line in fh if line.strip()}
    except Exception:
        return set()


def skip_nats_checks(bot, consumer_exists, nats_enabled):
    """True when NATS signals do not apply to this bot.

    Push-intake bots never pull from NATS. A bot with no consumer and
    no membership listing is likewise not on NATS; a listed bot whose
    consumer is missing is a real signal and must not be skipped.
    """
    if bot in PUSH_INTAKE_BOTS:
        return True
    return (not consumer_exists and nats_enabled is not None
            and bot not in nats_enabled)


def send_alert(bot, signal, reason, dry_run):
    """Alert the overseer and the affected bot itself.

    The overseer gets task <signal>-<bot>; the bot gets <signal>-<bot>-self
    (distinct task ids: tasks.json is keyed by id, so the two sends
    must not share one). Both carry the same gap data.
    """
    if not dry_run and not (CLIENT and KEY_FILE and SECRET_FILE and A2A_URL):
        log("A2A client/key/secret/url not configured; cannot send alert")
        return False
    if signal == "telegram-daemon-silence":
        # Server infrastructure, the overseer's lane: the daemon is a
        # systemd unit on the server, not on the bot's own runtime
        # and not its A2A intake. Self-alerting the bot only wakes it
        # to report (correctly) that no such unit exists on its
        # runtime and to call the check obsolete, while the real
        # server unit still needs watching. Overseer only.
        svc = DAEMONS.get(bot, ("telegram-daemon@%s" % bot,))[0]
        tasks = [
            (OVERSEER_ID, f"{signal}-{bot}",
             f"[intake-silence-watch, automated] Overseer - the "
             f"server-side Telegram daemon for {bot} (systemd unit "
             f"{svc}) looks silent: {reason}. This is the Telegram "
             f"bridge unit, not {bot}'s A2A intake and not a unit on "
             f"{bot}'s own runtime; no self-alert was sent to {bot}. "
             f"Please check it on the server and reply here when it "
             f"is fixed or if this alert is wrong."),
        ]
    else:
        tasks = [
            (OVERSEER_ID, f"{signal}-{bot}",
             f"[intake-silence-watch, automated] Overseer - the watcher "
             f"thinks {bot}'s intake has gone silent: {reason}. Please check "
             f"it and reply here when it is fixed or if this alert is wrong."),
            (bot, f"{signal}-{bot}-self",
             f"[intake-silence-watch, automated] {bot} - the watcher "
             f"thinks YOUR intake has gone silent: {reason}. Please check it "
             f"from your side and reply here when it is fixed or if this "
             f"alert is wrong."),
        ]
    ok_all = True
    for to, task_id, question in tasks:
        if dry_run:
            log(f"DRY-RUN would alert {to} about {bot} ({signal}): {reason}")
            continue
        cmd = [
            "python3", CLIENT, "--url", A2A_URL, "--key-file", KEY_FILE,
            "send", "--from", SENDER_ID, "--to", to, "--type", "request",
            "--task", task_id, "--payload", json.dumps({"question": question}),
            "--secret-file", SECRET_FILE,
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            out = res.stdout.strip()
            ok = res.returncode == 0 and '"result"' in out
            log(f"alert {to} about {bot} ({signal}): rc={res.returncode} ok={ok}")
            if not ok:
                log(f"  alert output: {(out + res.stderr)[:300]}")
            ok_all = ok_all and ok
        except Exception as exc:
            log(f"alert {to} about {bot} ({signal}) failed: {exc}")
            ok_all = False
    return ok_all


def _positive_epoch(value):
    """Epoch seconds from a status/marker field, or None if unset.

    Daemons write last_poll_at=0 until their first poll completes
    (e.g. right after a restart, while the browser baseline runs).
    0/missing means "not yet", never "polled at the epoch" - treating
    it as a timestamp makes the age the raw current epoch and fires
    a false silence alert for every bot on every fleet restart
    (2026-12-15 22:43 UTC, all five daemons).
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _service_start_epoch(svc):
    """systemd ActiveEnterTimestamp for svc as epoch seconds, or None."""
    try:
        proc = subprocess.run(
            ["systemctl", "show", svc, "-p", "ActiveEnterTimestamp",
             "--value"], capture_output=True, text=True, timeout=10)
        text = (getattr(proc, "stdout", "") or "").strip()
        if not text or text in ("n/a", "0"):
            return None
        from datetime import datetime, timezone
        return datetime.strptime(
            text, "%a %Y-%m-%d %H:%M:%S %Z").replace(
                tzinfo=timezone.utc).timestamp()
    except Exception:
        return None


def check_daemon(bot, now, entry=None):
    """Telegram-daemon silence for one bot. Returns a list of reasons.

    entry is the bot's persisted watcher state dict; transient
    signals (last_poll_ok false) are tracked there so only sustained
    failures alert. Callers must pass the real entry - a throwaway
    dict re-arms the first-seen timer on every cycle.
    """
    if entry is None:
        entry = {}
    svc, status_path = DAEMONS[bot]
    # Staged relogin / maintenance: a watchdog.disabled flag beside
    # status.json means the daemon is down on purpose (headed
    # browser picker open for a human login). Alerting here wakes an
    # auto-repair worker that removes the flag and restarts the
    # staged units, sabotaging the relogin.
    flag = os.path.join(os.path.dirname(status_path), "watchdog.disabled")
    if os.path.exists(flag):
        log(f"{bot}: watchdog.disabled present ({flag}) - "
            f"staged/maintenance, skipping daemon-silence alert")
        entry.pop("daemon_poll_not_ok_since", None)
        return []
    reasons = []
    poll_age = None
    try:
        with open(status_path) as fh:
            status = json.load(fh)
    except Exception as exc:
        reasons.append(f"daemon status file {status_path} unreadable: {exc}")
        status = {}
    if status:
        last_poll = _positive_epoch(status.get("last_poll_at"))
        if last_poll is not None:
            age = now - last_poll
            poll_age = age
            if age > DAEMON_POLL_STALE_SECONDS:
                reasons.append(
                    f"telegram daemon last_poll_at is {int(age)}s old "
                    f"(>{DAEMON_POLL_STALE_SECONDS // 60} min; "
                    f"polls every 30s)")
        else:
            # No poll yet since (re)start. Only alert once the daemon
            # has had the full stale window to make its first poll,
            # measured from service start (status ts / file mtime as
            # fallback) - never from epoch 0.
            since = _service_start_epoch(svc)
            if since is None:
                since = _positive_epoch(status.get("ts"))
            if since is None:
                try:
                    since = os.path.getmtime(status_path)
                except Exception:
                    since = None
            if since is not None and now - since > DAEMON_POLL_STALE_SECONDS:
                reasons.append(
                    f"telegram daemon has not polled yet "
                    f"(last_poll_at unset) {int(now - since)}s after "
                    f"start (>{DAEMON_POLL_STALE_SECONDS // 60} min; "
                    f"polls every 30s)")
        if status.get("last_poll_ok") is False:
            # Sustained-only (2026-12-17): one failed
            # getUpdates (e.g. connection reset) flips this false and
            # the daemon retries in 5s, so a single 5-min sample
            # catching it is a blip, not silence. Repeated failures
            # keep refreshing last_poll_at, so poll age alone cannot
            # catch a real getUpdates outage - require the false to
            # persist across samples for the full stale window.
            first = _positive_epoch(entry.get("daemon_poll_not_ok_since"))
            if first is None:
                entry["daemon_poll_not_ok_since"] = now
                log(f"{bot}: last_poll_ok false (first seen, watching)")
            elif now - first > DAEMON_POLL_NOT_OK_STALE_SECONDS:
                reasons.append(
                    f"telegram daemon last_poll_ok has been false for "
                    f"{int(now - first)}s "
                    f"(>{DAEMON_POLL_NOT_OK_STALE_SECONDS // 60} min; "
                    f"getUpdates keeps failing)")
        else:
            entry.pop("daemon_poll_not_ok_since", None)
        # pending_updates is NOT a silence signal (2026-12-17
        # false alert): the daemon sets it to the size of the last
        # getUpdates batch before processing it inline, so pending>0
        # with a fresh poll just means a message arrived and is
        # being handled. A batch that truly wedges stops polling,
        # which the last_poll_at age check above already catches.
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "--quiet", svc], timeout=10)
        active = proc.returncode == 0
    except Exception as exc:
        active = False
        reasons.append(f"systemctl is-active {svc} failed: {exc}")
    if not active:
        # Restart race: another watchdog can restart a daemon in the
        # same second this 5-min watcher samples is-active, so a
        # momentary inactive with a fresh poll is a restart in
        # flight, not silence. A daemon that stays down stops
        # polling, so by the next cycle the poll is stale and the
        # alert fires then.
        if poll_age is not None and poll_age <= DAEMON_POLL_STALE_SECONDS:
            log(f"{bot}: {svc} not active but last poll "
                f"{int(poll_age)}s ago - restart transient, not alerting")
        else:
            reasons.append(f"service {svc} is not active")
    return reasons


def check_fallback_marker(bot, now):
    """NATS-fallback marker for one bot. Returns (reason or None, watching)."""
    path = os.path.join(PENDING_DIR, f"{bot}-nats-fallback.json")
    try:
        with open(path) as fh:
            marker = json.load(fh)
    except Exception:
        return None, False
    if not isinstance(marker, dict):
        return None, False
    first_seen = _positive_epoch(marker.get("first_seen"))
    if first_seen is None:
        # Same unset-epoch guard as last_poll_at: fall back to the
        # marker file's mtime instead of reporting the raw epoch.
        try:
            first_seen = os.path.getmtime(path)
        except Exception:
            return None, True
    age = now - first_seen
    count = marker.get("count", 1)
    err = (marker.get("error") or "nats-fetch-failed")[:200]
    if age > FALLBACK_STALE_SECONDS:
        return (
            f"NATS fetch failing for {int(age)}s ({count} failures, "
            f"last: {err}); intake is on the A2A-list fallback",
            True)
    return None, True


async def main():
    dry_run = "--dry-run" in sys.argv
    now = time.time()
    state = load_state()
    if not NATS_URL:
        log("NATS_URL is not set; cannot connect")
        return 2
    try:
        nc = await nats.connect(NATS_URL, **nats_connect_kwargs())
    except Exception as exc:
        log(f"NATS connect fail: {exc}")
        return 2
    js = nc.jetstream()
    nats_enabled = load_nats_enabled_bots()
    log("nats-enabled bots: %s" % (
        "unconfigured" if nats_enabled is None
        else sorted(nats_enabled) or "none"))
    for bot in BOTS:
        entry = state.get(bot, {})
        # Migrate the pre-P1 single cooldown: it guarded the NATS signal.
        if "last_alert_nats" not in entry and entry.get("last_alert"):
            entry["last_alert_nats"] = entry["last_alert"]

        def alert_if_due(signal, reasons):
            if not reasons:
                return
            key = f"last_alert_{signal}"
            last_alert = entry.get(key, 0)
            text = "; ".join(reasons)
            if now - last_alert > ALERT_COOLDOWN_SECONDS:
                if send_alert(bot, signal, text, dry_run):
                    # A dry run must never arm the cooldown: nothing was
                    # sent, so a real alert an hour later must still fire.
                    if not dry_run:
                        entry[key] = now
            else:
                log(f"{bot} ({signal}): silent ({text}) - alert cooldown")

        # ---- NATS consumer signals (unchanged from the Dec 1 version) ----
        nats_reasons = []
        try:
            info = await js.consumer_info(STREAM, f"{bot}-intake")
            num_pending = info.num_pending
            ack_pending = info.num_ack_pending
            consumer_exists = True
            consumer_exc = None
        except Exception as exc:
            consumer_exists = False
            consumer_exc = exc
            num_pending = 0
            ack_pending = 0
        if skip_nats_checks(bot, consumer_exists, nats_enabled):
            # Not on NATS intake: no consumer is expected. Clear stale
            # NATS tracking so a future flip-back starts clean, run the
            # (independent) Telegram daemon check, and move on.
            log(f"{bot}: not on NATS intake (push-authoritative or "
                f"consumer missing / not in membership file) - "
                f"skipping NATS checks")
            entry.pop("pending_since", None)
            entry["pending_ids"] = {}
            daemon_reasons = check_daemon(bot, now, entry)
            alert_if_due("telegram-daemon-silence", daemon_reasons)
            state[bot] = entry
            continue
        if not consumer_exists:
            # Missing consumer is itself a silence signal (intake never
            # flipped, or the consumer was deleted) - do NOT skip the
            # pending-file check below.
            nats_reasons.append(
                f"consumer {bot}-intake missing: {consumer_exc}")
        # Sustained num_pending: messages waiting, consumer not pulling.
        if num_pending > 0:
            first = entry.get("pending_since")
            if first is None:
                entry["pending_since"] = now
                log(f"{bot}: num_pending={num_pending} (first seen, watching)")
            elif now - first > NUM_PENDING_STALE_SECONDS:
                nats_reasons.append(
                    f"consumer {bot}-intake has num_pending={num_pending} "
                    f"for {int(now - first)}s (messages arriving but not "
                    f"being pulled) and ack_pending={ack_pending}")
        else:
            entry.pop("pending_since", None)
        # Stale pending file: returned but never acked. The file is
        # rewritten every tick, so its mtime is always fresh - track the
        # first-seen time of each pending id in our own state instead.
        pending_path = os.path.join(PENDING_DIR, f"{bot}-pending.json")
        try:
            pending = json.load(open(pending_path))
        except Exception:
            pending = []
        seen_pending = entry.get("pending_ids", {})
        current_ids = set()
        if isinstance(pending, list):
            for item in pending:
                pid = item.get("id") if isinstance(item, dict) else None
                if pid:
                    current_ids.add(pid)
                    if pid not in seen_pending:
                        seen_pending[pid] = now
        # Drop ids that are gone from the file.
        seen_pending = {pid: ts for pid, ts in seen_pending.items()
                        if pid in current_ids}
        entry["pending_ids"] = seen_pending
        stale_ids = [pid for pid, ts in seen_pending.items()
                     if now - ts > PENDING_STALE_SECONDS]
        if stale_ids:
            ages = ", ".join(
                f"{pid} ({int(now - seen_pending[pid])}s)"
                for pid in stale_ids[:3])
            nats_reasons.append(
                f"pending file {pending_path} still holds {len(stale_ids)} "
                f"entr(ies) after {PENDING_STALE_SECONDS // 60}+ min: {ages}")
        alert_if_due("nats-intake-silence", nats_reasons)

        # ---- NATS fallback marker (P1, 2026-12-01) ----
        fb_reason, fb_watching = check_fallback_marker(bot, now)
        if fb_watching and fb_reason is None:
            log(f"{bot}: NATS fallback marker present, watching")
        alert_if_due("nats-fallback",
                     [fb_reason] if fb_reason else [])

        # ---- Telegram daemon silence (P1, 2026-12-01) ----
        daemon_reasons = check_daemon(bot, now, entry)
        alert_if_due("telegram-daemon-silence", daemon_reasons)

        state[bot] = entry
    if not dry_run:
        save_state(state)
    await nc.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
