#!/usr/bin/env python3
"""browser_mcp_watchdog.py — config-driven self-healing watchdog for browser-MCP bots.

Stdlib-only Python 3. Public generalized code: no real bot names, IPs, paths, or tokens.
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional


def _load_json(path: str) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _save_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _append_jsonl(path: str, record: Dict[str, Any]) -> None:
    if not path:
        return
    line = json.dumps(record, sort_keys=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _now() -> float:
    return time.time()


def classify(sample: Dict[str, Any], now: float, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Classify a bot sample into healthy/unhealthy with reasons and flags."""
    stale_s = float(cfg.get("stale_status_s", 180))
    status = sample.get("status") or {}
    shim = sample.get("shim") or {}
    shim_error = sample.get("shim_error")
    status_error = sample.get("status_error")

    reasons: List[str] = []
    immediate = False
    idle_down = False
    recycle_due = False
    healthy = True

    ts = status.get("ts") if isinstance(status, dict) else None
    status_missing = status_error is not None or not isinstance(status, dict) or ts is None
    status_stale = (not status_missing) and (now - float(ts) > stale_s)

    if status_missing or status_stale:
        reasons.append("status_stale_or_missing")
        healthy = False

    if shim_error:
        reasons.append("shim_unreachable")
        healthy = False

    last_poll_ok = bool(status.get("last_poll_ok")) if isinstance(status, dict) else False
    muse_ok = bool(status.get("muse_ok")) if isinstance(status, dict) else False
    pending_updates = int(status.get("pending_updates", 0) or 0) if isinstance(status, dict) else 0
    in_turn = bool(status.get("in_turn")) if isinstance(status, dict) else False
    turn_started_at = status.get("turn_started_at") if isinstance(status, dict) else None
    browser_running = bool(shim.get("browserRunning")) if isinstance(shim, dict) else False
    logged_in = bool(shim.get("loggedIn")) if isinstance(shim, dict) else False
    composer_ready = bool(shim.get("composerReady")) if isinstance(shim, dict) else False
    auth_state = shim.get("authState") if isinstance(shim, dict) else None

    if not status_missing and not status_stale and not last_poll_ok:
        reasons.append("poll_not_ok")
        healthy = False

    if not status_missing and not status_stale and last_poll_ok and not muse_ok:
        reasons.append("muse_ok_false")
        healthy = False

    if browser_running and not logged_in and not composer_ready:
        reasons.append("sidebar_auth_fail")
        turn_age = (now - float(turn_started_at)) if (in_turn and isinstance(turn_started_at,(int,float)) and turn_started_at) else 0
        if pending_updates > 0 or (in_turn and turn_age > 300):
            immediate = True
        healthy = False

    if browser_running and logged_in and not composer_ready:
        reasons.append("composer_not_ready")
        healthy = False

    if browser_running and auth_state == "auth_failed":
        reasons.append("auth_failed")
        turn_age = (now - float(turn_started_at)) if (in_turn and isinstance(turn_started_at,(int,float)) and turn_started_at) else 0
        if pending_updates > 0 or (in_turn and turn_age > 300):
            immediate = True
        healthy = False

    if (not browser_running) and muse_ok and last_poll_ok and not shim_error:
        idle_down = True


    shim_age = shim.get("shimAgeS") if isinstance(shim, dict) else None
    shim_cpu = shim.get("shimCpuPct") if isinstance(shim, dict) else None
    max_age = float(cfg.get("shim_max_age_s", 86400))
    max_cpu = float(cfg.get("shim_max_cpu_pct", 90))
    age_over = shim_age is not None and float(shim_age) > max_age
    cpu_over = shim_cpu is not None and float(shim_cpu) > max_cpu
    if age_over or cpu_over:
        # Age/CPU is secondary: recycle only when idle, never mid-turn
        # or with queued work, and never as an unhealthy verdict alone.
        if idle_down or (not in_turn and pending_updates == 0):
            recycle_due = True

    return {
        "healthy": healthy,
        "immediate": immediate,
        "reasons": reasons,
        "idle_down": idle_down,
        "recycle_due": recycle_due,
        # A restart can clear a wedged renderer once, but it cannot fix
        # a genuinely logged-out profile. Track auth separately so the
        # watchdog escalates instead of restart-looping on auth_failed;
        # only a real logged-in + composer-ready sample clears it
        # (idle-down proves nothing about auth).
        "auth_failed": "auth_failed" in reasons or "sidebar_auth_fail" in reasons,
        "auth_ok": bool(browser_running and logged_in and composer_ready),
    }


def decide(bot_state: Dict[str, Any], classification: Dict[str, Any], now: float, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Decide watchdog action from classification and per-bot persistent state."""
    cooldown_s = float(cfg.get("cooldown_s", 600))
    failures_to_restart = int(cfg.get("failures_to_restart", 2))
    max_failed_restarts = int(cfg.get("max_failed_restarts", 2))
    dry_run = bool(cfg.get("dry_run", True))

    healthy = bool(classification.get("healthy"))
    immediate = bool(classification.get("immediate"))
    idle_down = bool(classification.get("idle_down"))
    recycle_due = bool(classification.get("recycle_due"))
    reasons = classification.get("reasons", [])

    consecutive_failures = int(bot_state.get("consecutive_failures", 0))
    restarts_this_incident = int(bot_state.get("restarts_this_incident", 0))
    auth_restarts = int(bot_state.get("auth_restarts", 0) or 0)
    max_auth_restarts = int(cfg.get("max_auth_restarts", 1))
    escalated = bool(bot_state.get("escalated", False))
    cooldown_until = float(bot_state.get("cooldown_until", 0) or 0)

    action = "none"
    reason = ""

    if healthy:
        consecutive_failures = 0
        restarts_this_incident = 0
        escalated = False
        if recycle_due and now >= cooldown_until:
            action = "recycle"
            reason = "idle_recycle_due"
        else:
            action = "none"
            reason = "healthy"
    else:
        consecutive_failures += 1
        if now < cooldown_until:
            action = "none"
            reason = "cooldown"
        elif immediate or consecutive_failures >= failures_to_restart:
            if classification.get("auth_failed") and auth_restarts >= max_auth_restarts:
                # Restart already tried for this auth incident and auth
                # still fails: a human re-login is needed. Escalate
                # once, then stop restarting until auth_ok resets this.
                if escalated:
                    action = "none"
                    reason = "already_escalated_auth"
                else:
                    action = "escalate"
                    reason = "auth_failed_needs_relogin"
                    escalated = True
            elif restarts_this_incident >= max_failed_restarts:
                if escalated:
                    action = "none"
                    reason = "already_escalated"
                else:
                    action = "escalate"
                    reason = "max_failed_restarts"
                    escalated = True
            else:
                action = "restart"
                reason = "immediate" if immediate else "failure_threshold"

    if dry_run:
        mapping = {
            "restart": "would_restart",
            "recycle": "would_recycle",
            "escalate": "would_escalate",
        }
        action = mapping.get(action, action)

    return {
        "action": action,
        "reason": reason,
        "consecutive_failures": consecutive_failures,
        "restarts_this_incident": restarts_this_incident,
        "escalated": escalated,
        "cooldown_until": cooldown_until,
    }


def verify_healthy(sample: Dict[str, Any], now: float, cfg: Dict[str, Any]) -> bool:
    """Return True only if the sample is freshly healthy or cleanly idle-down."""
    stale_s = float(cfg.get("stale_status_s", 180))
    status = sample.get("status") or {}
    shim = sample.get("shim") or {}
    shim_error = sample.get("shim_error")
    status_error = sample.get("status_error")

    if status_error or not isinstance(status, dict) or status.get("ts") is None:
        return False
    if now - float(status.get("ts")) > stale_s:
        return False
    if not bool(status.get("last_poll_ok")):
        return False
    if not bool(status.get("muse_ok")):
        return False
    if shim_error:
        return False

    browser_running = bool(shim.get("browserRunning")) if isinstance(shim, dict) else False
    logged_in = bool(shim.get("loggedIn")) if isinstance(shim, dict) else False
    composer_ready = bool(shim.get("composerReady")) if isinstance(shim, dict) else False

    if not browser_running:
        return bool(status.get("muse_ok")) and bool(status.get("last_poll_ok")) and not shim_error
    return logged_in and composer_ready


def timing_summary(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize per-message timing records."""
    stages = [
        "telegram_recv", "daemon_ack", "shim_start", "composer_ready",
        "prompt_sent", "first_delta", "reply_complete", "telegram_sent",
    ]
    seen_ids: set = set()
    duplicates = 0
    totals: List[float] = []
    lost = 0

    for rec in records:
        mid = rec.get("message_id")
        if mid is not None:
            if mid in seen_ids:
                duplicates += 1
            else:
                seen_ids.add(mid)
        if rec.get("telegram_sent") is None or rec.get("telegram_recv") is None:
            lost += 1
            continue
        try:
            totals.append(float(rec["telegram_sent"]) - float(rec["telegram_recv"]))
        except (TypeError, ValueError):
            lost += 1

    def percentile(sorted_vals: List[float], rank: float) -> Optional[float]:
        if not sorted_vals:
            return None
        k = max(1, int(__import__("math").ceil(rank / 100.0 * len(sorted_vals))))
        return sorted_vals[k - 1]

    totals.sort()
    count = len(totals)
    median = percentile(totals, 50) if totals else None
    p90 = percentile(totals, 90) if totals else None

    return {
        "count": count,
        "median_s": median,
        "p90_s": p90,
        "lost": lost,
        "duplicates": duplicates,
    }


def _default_fetch(bot: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    sample: Dict[str, Any] = {"status": None, "shim": None, "shim_error": None, "status_error": None}
    status_file = bot.get("status_file")
    if status_file:
        data = _load_json(status_file)
        if data is None:
            sample["status_error"] = "unreadable"
        else:
            sample["status"] = data

    url = bot.get("shim_health_url")
    if url:
        try:
            # /health on an auth-failed shim re-probes (multi-second);
            # a 5s timeout mislabels slow-but-alive as shim_unreachable
            # and hides the real auth_failed verdict.
            timeout_s = float(cfg.get("shim_health_timeout_s", 15))
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:
                body = resp.read().decode("utf-8")
                sample["shim"] = json.loads(body)
        except Exception as exc:  # noqa: BLE001
            sample["shim_error"] = str(exc)
    return sample


def _default_restart(bot: Dict[str, Any], cfg: Dict[str, Any]) -> bool:
    muse = bot.get("muse_service")
    daemon = bot.get("daemon_service")
    units = [u for u in (muse, daemon) if u]
    if not units:
        return False
    # Least privilege by default: plain systemctl restart, authorized
    # by a polkit rule granting this user verb restart on exactly the
    # guarded units (see browser-mcp-watchdog.polkit.rules.example).
    # restart_use_sudo=true is an explicit opt-in fallback only; it must
    # be a real JSON boolean. Always report the real return code.
    use_sudo = cfg.get("restart_use_sudo") is True
    cmd = (["sudo", "-n"] if use_sudo else []) + ["systemctl", "restart"] + units
    try:
        r = subprocess.run(cmd, check=False, timeout=30)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _run_escalation_command(cfg: Dict[str, Any], bot: str, reason: str) -> bool:
    """Optional operator ping on escalation: cfg escalation_command is an
    argv list; {bot}/{reason} are substituted. No shell. Best-effort."""
    cmd = cfg.get("escalation_command")
    if not isinstance(cmd, list) or not cmd:
        return False
    argv = [str(a).replace("{bot}", bot).replace("{reason}", reason) for a in cmd]
    try:
        return subprocess.run(argv, check=False, timeout=30).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _call_fetch(fetch_fn, bot, cfg):
    try:
        return fetch_fn(bot, cfg)
    except TypeError:
        return fetch_fn(bot)


def group_timing_events(events):
    """Group daemon stage events ({stage, message_id, at|ts}) into
    per-message records for timing_summary()."""
    by_id = {}
    for e in events:
        mid = e.get("message_id")
        stage = e.get("stage")
        if mid is None or not stage:
            continue
        rec = by_id.setdefault(mid, {"message_id": mid})
        rec[stage] = e.get("at", e.get("ts"))
    return list(by_id.values())


def run_once(
    cfg: Dict[str, Any],
    now: Optional[float] = None,
    restart_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], bool]] = None,
    fetch_fn: Optional[Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Run a single watchdog cycle across all configured bots."""
    if now is None:
        now = _now()
    if restart_fn is None:
        restart_fn = _default_restart
    if fetch_fn is None:
        fetch_fn = _default_fetch

    lock_file = cfg.get("lock_file")
    if lock_file:
        try:
            lock_fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, BlockingIOError):
            return [{"action": "skipped_locked"}]
    else:
        lock_fd = None

    state_file = cfg.get("state_file")
    state: Dict[str, Any] = _load_json(state_file) or {}
    if not isinstance(state, dict):
        state = {}

    dry_run = bool(cfg.get("dry_run", True))
    interval_s = float(cfg.get("interval_s", 60))
    verify_timeout_s = float(cfg.get("verify_timeout_s", 90))
    verify_poll_s = float(cfg.get("verify_poll_s", 5))
    cooldown_s = float(cfg.get("cooldown_s", 600))
    max_failed_restarts = int(cfg.get("max_failed_restarts", 2))
    escalation_file = cfg.get("escalation_file")

    results: List[Dict[str, Any]] = []
    bots = cfg.get("bots", []) or []
    selected_bot = None  # set by main via env or argument injection if desired

    for bot in bots:
        name = bot.get("name", "unknown")
        if not bot.get("enabled", True):
            results.append({"bot": name, "action": "disabled", "reason": "not_enabled"})
            continue
        flag = bot.get("disable_flag_file")
        if flag and os.path.exists(flag):
            results.append({"bot": name, "action": "disabled", "reason": "disable_flag"})
            continue

        bot_state = state.get(name, {})
        if not isinstance(bot_state, dict):
            bot_state = {}

        sample = _call_fetch(fetch_fn, bot, cfg)
        classification = classify(sample, now, cfg)
        decision = decide(bot_state, classification, now, cfg)

        action = decision["action"]
        consecutive_failures = decision["consecutive_failures"]
        restarts_this_incident = decision["restarts_this_incident"]
        escalated = decision["escalated"]
        cooldown_until = decision["cooldown_until"]

        result: Dict[str, Any] = {
            "bot": name,
            "healthy": classification["healthy"],
            "reasons": classification["reasons"],
            "action": action,
            "consecutive_failures": consecutive_failures,
            "dry_run": dry_run,
            # Transient vs sustained (round 13): a first failure with no
            # action is a transient candidate — it only counts as a
            # self-recovered transient if the next cycle is healthy.
            # Sustained = 2+ consecutive failures or a restart/escalate
            # action. Soak gates FAIL on sustained; transients are
            # budgeted (probe flakiness during DOM re-render is
            # inherent; zero-tolerance made the gate unachievable
            # without masking real wedges).
            "transient": (not classification["healthy"]
                          and consecutive_failures == 1
                          and action == "none"),
            "sustained": (not classification["healthy"]
                          and (consecutive_failures >= 2
                               or action in ("restart", "escalate",
                                             "would_restart",
                                             "would_escalate"))),
        }

        if action in ("restart", "recycle", "escalate", "would_restart", "would_recycle", "would_escalate"):
            real_action = action.replace("would_", "")
            if not dry_run:
                if real_action in ("restart", "recycle"):
                    restarted = _call_fetch(restart_fn, bot, cfg)
                    result["restart_attempted"] = restarted
                    verified = False
                    t = now
                    if restarted:
                        deadline = now + verify_timeout_s
                        t = now
                        _t0 = _now()
                        while t < deadline:
                            time.sleep(min(verify_poll_s, max(0.0, deadline - t)))
                            t = now + (_now() - _t0)
                            try:
                                resample = _call_fetch(fetch_fn, bot, cfg)
                            except Exception:  # noqa: BLE001
                                resample = sample
                            if verify_healthy(resample, t, cfg):
                                verified = True
                                break
                    if verified:
                        consecutive_failures = 0
                        restarts_this_incident = 0
                        escalated = False
                        cooldown_until = t + cooldown_s
                        result["recovered"] = True
                    else:
                        restarts_this_incident += 1
                        # A restart command the OS refused never happened:
                        # retry on the next cycle (short cooldown), not
                        # after the full post-restart cooldown, and
                        # escalate at once so a human hears about it.
                        command_failed = not restarted
                        cooldown_until = t + (
                            float(cfg.get("restart_failed_cooldown_s", 60))
                            if command_failed else cooldown_s)
                        result["recovered"] = False
                        if (command_failed or
                                restarts_this_incident >= max_failed_restarts) and not escalated:
                            escalated = True
                            reason = ("restart_command_failed" if command_failed
                                      else "max_failed_restarts")
                            if escalation_file:
                                _append_jsonl(escalation_file, {
                                    "ts": t, "bot": name, "action": "escalate",
                                    "reason": reason,
                                    "restarts_this_incident": restarts_this_incident,
                                })
                            _run_escalation_command(cfg, name, reason)
                            action = "escalate"
                            result["escalated"] = True
                elif real_action == "escalate":
                    if escalation_file:
                        _append_jsonl(escalation_file, {
                            "ts": now, "bot": name, "action": "escalate",
                            "reason": decision.get("reason", "escalate"),
                            "consecutive_failures": consecutive_failures,
                        })
                    _run_escalation_command(cfg, name, decision.get("reason", "escalate"))
                    result["escalated"] = True
            else:
                result["would_action"] = real_action

        auth_restarts = int(bot_state.get("auth_restarts", 0) or 0)
        if classification.get("auth_ok"):
            auth_restarts = 0
        elif action in ("restart", "recycle") and not dry_run and classification.get("auth_failed"):
            auth_restarts += 1
        new_state = {
            "auth_restarts": auth_restarts,
            "consecutive_failures": consecutive_failures,
            "restarts_this_incident": restarts_this_incident,
            "escalated": escalated,
            "cooldown_until": cooldown_until,
            "last_restart_at": bot_state.get("last_restart_at"),
            "last_action": action,
            "last_reasons": classification["reasons"],
        }
        if action in ("restart", "recycle", "would_restart", "would_recycle") and not dry_run:
            new_state["last_restart_at"] = now
        state[name] = new_state

        result["restarts_this_incident"] = restarts_this_incident
        result["escalated"] = escalated
        result["cooldown_until"] = cooldown_until

        _append_jsonl(cfg.get("history_file", ""), {
            "ts": now, "bot": name, "healthy": classification["healthy"],
            "reasons": classification["reasons"], "action": action,
            "consecutive_failures": consecutive_failures, "dry_run": dry_run,
        })
        results.append(result)

    if state_file:
        _save_json(state_file, state)

    if lock_fd is not None:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass

    return results


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Browser-MCP watchdog")
    parser.add_argument("--config", required=True, help="Path to watchdog config JSON")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="Force dry-run mode")
    parser.add_argument("--bot", help="Only run this bot name")
    parser.add_argument("--interval", type=float, default=60, help="Loop interval seconds")
    args = parser.parse_args(argv)

    cfg = _load_json(args.config) or {}
    if args.dry_run:
        cfg["dry_run"] = True
    if args.interval:
        cfg["interval_s"] = args.interval

    if args.bot:
        cfg["bots"] = [b for b in (cfg.get("bots") or []) if b.get("name") == args.bot]

    def cycle() -> None:
        results = run_once(cfg)
        print(json.dumps(results, sort_keys=True))
        sys.stdout.flush()

    if args.once:
        cycle()
        return 0

    while True:
        cycle()
        time.sleep(float(cfg.get("interval_s", 60)))


if __name__ == "__main__":
    raise SystemExit(main())
