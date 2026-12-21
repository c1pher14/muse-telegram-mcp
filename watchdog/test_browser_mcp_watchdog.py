#!/usr/bin/env python3
"""Tests mapped to the five browser-MCP fixes.

Fix 1: self-healing watchdog (2 consecutive failures, cooldown, escalate
       after 2 failed restarts, dry-run/shadow, single-restarter lock).
Fix 2: auth vs DOM distinction (sidebar/DOM miss is never a logout;
       recycle on shim age/CPU only when idle).
Fix 3: wedged tab (composer never renders) is unhealthy; verify has no
       idle false-pass.
Fix 4: idle-down / cold-start is healthy, never restarted; queued work
       makes sidebar+auth failure immediate.
Fix 5: instrumentation timing summary (median/p90, lost, duplicates) and
       health history JSONL; one-flag rollback (disable flag / enabled).
"""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import browser_mcp_watchdog as w

NOW = 1_800_000_000.0
CFG = {
    "dry_run": False, "stale_status_s": 180, "cooldown_s": 600,
    "failures_to_restart": 2, "max_failed_restarts": 2,
    "verify_timeout_s": 1, "verify_poll_s": 0.01,
    "shim_max_age_s": 86400, "shim_max_cpu_pct": 90,
}


def sample(status=None, shim=None, shim_error=None, status_error=None):
    st = {"ts": NOW, "last_poll_at": NOW, "last_poll_ok": True,
          "pending_updates": 0, "in_turn": False, "turn_started_at": 0,
          "muse_ok": True, "shim_ok": True, "browser_state": "up"}
    if status:
        st.update(status)
    sh = {"browserRunning": True, "loggedIn": True, "composerReady": True}
    if shim:
        sh.update(shim)
    return {"status": st, "shim": sh,
            "shim_error": shim_error, "status_error": status_error}


def idle_sample(**kw):
    return sample(status={"browser_state": "idle-down"},
                  shim={"browserRunning": False, "loggedIn": False,
                        "composerReady": False}, **kw)


class Fix4IdleColdStart(unittest.TestCase):
    def test_idle_down_is_healthy_never_restart(self):
        c = w.classify(idle_sample(), NOW, CFG)
        self.assertTrue(c["healthy"], c)
        self.assertTrue(c["idle_down"])
        d = w.decide({}, c, NOW, CFG)
        self.assertEqual(d["action"], "none")

    def test_logged_out_alone_browser_down_no_failure(self):
        c = w.classify(idle_sample(), NOW, CFG)
        self.assertNotIn("sidebar_auth_fail", c["reasons"])
        self.assertNotIn("auth_failed", c["reasons"])

    def test_queued_sidebar_auth_fail_is_immediate(self):
        s = sample(status={"pending_updates": 3, "muse_ok": False},
                   shim={"loggedIn": False, "composerReady": False})
        c = w.classify(s, NOW, CFG)
        self.assertFalse(c["healthy"])
        self.assertTrue(c["immediate"], c)
        d = w.decide({}, c, NOW, CFG)
        self.assertEqual(d["action"], "restart")

    def test_sidebar_auth_fail_idle_not_immediate(self):
        s = sample(status={"muse_ok": False},
                   shim={"loggedIn": False, "composerReady": False})
        c = w.classify(s, NOW, CFG)
        self.assertFalse(c["healthy"])
        self.assertFalse(c["immediate"], c)


class Fix1Watchdog(unittest.TestCase):
    def bad(self):
        # Quinn Dec-15 pattern: poll ok, shim up, muse_ok False.
        return w.classify(sample(status={"muse_ok": False}), NOW, CFG)

    def test_poll_ok_is_not_healthy(self):
        c = self.bad()
        self.assertFalse(c["healthy"])
        self.assertIn("muse_ok_false", c["reasons"])

    def test_single_failure_no_restart_second_fires(self):
        d1 = w.decide({}, self.bad(), NOW, CFG)
        self.assertEqual(d1["action"], "none")
        self.assertEqual(d1["consecutive_failures"], 1)
        d2 = w.decide({"consecutive_failures": 1}, self.bad(), NOW, CFG)
        self.assertEqual(d2["action"], "restart")
        self.assertEqual(d2["consecutive_failures"], 2)

    def test_transient_recovers_no_restart(self):
        good = w.classify(sample(), NOW, CFG)
        d = w.decide({"consecutive_failures": 1}, good, NOW, CFG)
        self.assertEqual(d["action"], "none")
        self.assertEqual(d["consecutive_failures"], 0)

    def test_cooldown_blocks_restart_loop(self):
        st = {"consecutive_failures": 5, "cooldown_until": NOW + 300}
        d = w.decide(st, self.bad(), NOW, CFG)
        self.assertEqual(d["action"], "none")

    def test_escalate_only_after_two_failed_restarts_once(self):
        st = {"consecutive_failures": 2, "restarts_this_incident": 1}
        self.assertEqual(w.decide(st, self.bad(), NOW, CFG)["action"],
                         "restart")
        st["restarts_this_incident"] = 2
        self.assertEqual(w.decide(st, self.bad(), NOW, CFG)["action"],
                         "escalate")
        st["escalated"] = True
        self.assertEqual(w.decide(st, self.bad(), NOW, CFG)["action"],
                         "none")

    def test_dry_run_would_restart_no_counter_mutation(self):
        cfg = dict(CFG, dry_run=True)
        d = w.decide({"consecutive_failures": 1,
                      "restarts_this_incident": 0}, self.bad(), NOW, cfg)
        self.assertEqual(d["action"], "would_restart")

    def test_stale_status_and_dead_shim_unhealthy(self):
        c = w.classify(sample(status={"ts": NOW - 9999}), NOW, CFG)
        self.assertFalse(c["healthy"])
        c = w.classify(sample(shim_error="refused"), NOW, CFG)
        self.assertFalse(c["healthy"])
        self.assertIn("shim_unreachable", c["reasons"])


class Fix2AuthVsDom(unittest.TestCase):
    def test_dom_not_ready_is_not_logout(self):
        s = sample(shim={"loggedIn": True, "composerReady": False,
                         "authState": "dom_not_ready"})
        c = w.classify(s, NOW, CFG)
        self.assertIn("composer_not_ready", c["reasons"])
        self.assertNotIn("auth_failed", c["reasons"])
        self.assertNotIn("sidebar_auth_fail", c["reasons"])

    def test_probe_error_is_not_logout(self):
        s = sample(shim={"loggedIn": False, "composerReady": True,
                         "authState": "probe_error"})
        c = w.classify(s, NOW, CFG)
        self.assertNotIn("auth_failed", c["reasons"])
        self.assertNotIn("sidebar_auth_fail", c["reasons"])

    def test_real_auth_failed_unhealthy(self):
        s = sample(status={"muse_ok": False},
                   shim={"loggedIn": False, "composerReady": False,
                         "authState": "auth_failed"})
        c = w.classify(s, NOW, CFG)
        self.assertFalse(c["healthy"])
        self.assertIn("auth_failed", c["reasons"])

    def test_shim_age_recycle_only_when_idle(self):
        old = {"shimAgeS": 999999}
        c = w.classify(sample(shim=old), NOW, CFG)
        self.assertTrue(c["healthy"], c)
        self.assertTrue(c["recycle_due"], c)
        busy = sample(status={"in_turn": True, "pending_updates": 1},
                      shim=old)
        c = w.classify(busy, NOW, CFG)
        self.assertTrue(c["healthy"], c)
        self.assertFalse(c["recycle_due"], c)


class Fix3WedgedTab(unittest.TestCase):
    def test_composer_never_renders_unhealthy(self):
        c = w.classify(sample(shim={"composerReady": False}), NOW, CFG)
        self.assertFalse(c["healthy"])
        self.assertIn("composer_not_ready", c["reasons"])

    def test_verify_no_false_pass(self):
        self.assertTrue(w.verify_healthy(sample(), NOW, CFG))
        self.assertTrue(w.verify_healthy(idle_sample(), NOW, CFG))
        # idle-down but muse_ok False: not verified
        bad_idle = idle_sample()
        bad_idle["status"]["muse_ok"] = False
        self.assertFalse(w.verify_healthy(bad_idle, NOW, CFG))
        # browser up, composer wedged: not verified
        self.assertFalse(w.verify_healthy(
            sample(shim={"composerReady": False}), NOW, CFG))
        # browser up, logged out: not verified
        self.assertFalse(w.verify_healthy(
            sample(shim={"loggedIn": False}), NOW, CFG))
        # shim dead: not verified
        self.assertFalse(w.verify_healthy(
            sample(shim_error="x"), NOW, CFG))


class Fix5InstrumentationAndRollout(unittest.TestCase):
    def test_timing_summary_median_p90_lost_dup(self):
        recs = []
        for i, total in enumerate([10, 20, 30, 40, 100]):
            recs.append({"message_id": i, "telegram_recv": 0,
                         "daemon_ack": 1, "shim_start": 2,
                         "composer_ready": 3, "prompt_sent": 4,
                         "first_delta": 5, "reply_complete": total - 1,
                         "telegram_sent": total})
        recs.append({"message_id": 99, "telegram_recv": 0})  # lost
        recs.append(dict(recs[0]))  # duplicate id 0
        s = w.timing_summary(recs)
        self.assertEqual(s["lost"], 1)
        self.assertEqual(s["duplicates"], 1)
        self.assertIsNotNone(s["median_s"])
        self.assertLessEqual(s["median_s"], 30)
        self.assertIsNotNone(s["p90_s"])

    def _cfg(self, tmp, **over):
        cfg = dict(CFG)
        cfg.update({
            "state_file": os.path.join(tmp, "state.json"),
            "history_file": os.path.join(tmp, "history.jsonl"),
            "lock_file": os.path.join(tmp, "lock"),
            "escalation_file": os.path.join(tmp, "escalations.jsonl"),
            "bots": [{"name": "example-bot", "enabled": True,
                      "status_file": os.path.join(tmp, "status.json"),
                      "shim_health_url": "http://127.0.0.1:9/health",
                      "muse_service": "muse-mcp@example-bot.service",
                      "daemon_service":
                          "telegram-daemon@example-bot.service"}],
        })
        cfg.update(over)
        return cfg

    def test_run_once_dry_run_history_and_no_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp, dry_run=True)
            calls = []
            bad = sample(status={"muse_ok": False})
            fetch = lambda bot: bad
            restart = lambda bot: calls.append(bot["name"]) or True
            r1 = w.run_once(cfg, now=NOW, restart_fn=restart,
                            fetch_fn=fetch)
            r2 = w.run_once(cfg, now=NOW + 60, restart_fn=restart,
                            fetch_fn=fetch)
            self.assertEqual(r1[0]["action"], "none")
            # Round 13 transient/sustained semantics: first failure is
            # a transient candidate, second consecutive is sustained.
            self.assertTrue(r1[0]["transient"])
            self.assertFalse(r1[0]["sustained"])
            self.assertEqual(r2[0]["action"], "would_restart")
            self.assertFalse(r2[0]["transient"])
            self.assertTrue(r2[0]["sustained"])
            self.assertEqual(calls, [])  # dry-run never restarts
            hist = [json.loads(x) for x in
                    open(cfg["history_file"]).read().splitlines()]
            self.assertEqual(len(hist), 2)
            self.assertEqual(hist[1]["action"], "would_restart")

    def test_run_once_restart_recovers_and_cooldown(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            seq = [sample(status={"muse_ok": False}),
                   sample(status={"muse_ok": False}),
                   sample(), sample()]
            fetch = lambda bot: seq.pop(0) if seq else sample()
            calls = []
            restart = lambda bot: calls.append(bot["name"]) or True
            w.run_once(cfg, now=NOW, restart_fn=restart, fetch_fn=fetch)
            r = w.run_once(cfg, now=NOW + 60, restart_fn=restart,
                           fetch_fn=fetch)
            self.assertEqual(calls, ["example-bot"])
            self.assertIn(r[0]["action"], ("restart", "restarted",
                                           "recovered"))
            state = json.load(open(cfg["state_file"]))
            bot_state = state["example-bot"]
            self.assertGreater(bot_state.get("cooldown_until", 0), NOW)

    def test_disable_flag_is_one_flag_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._cfg(tmp)
            flag = os.path.join(tmp, "disabled")
            open(flag, "w").write("1")
            cfg["bots"][0]["disable_flag_file"] = flag
            r = w.run_once(cfg, now=NOW,
                           restart_fn=lambda bot: True,
                           fetch_fn=lambda bot: sample(
                               status={"muse_ok": False}))
            self.assertEqual(r[0]["action"], "disabled")


class AuthRestartLoop(unittest.TestCase):
    def auth_sample(self):
        return sample(status={"muse_ok": False, "shim_ok": False},
                      shim={"loggedIn": False, "composerReady": False,
                            "authState": "auth_failed"})

    def test_auth_failed_flags(self):
        c = w.classify(self.auth_sample(), NOW, CFG)
        self.assertTrue(c["auth_failed"], c)
        self.assertFalse(c["auth_ok"], c)
        c2 = w.classify(sample(), NOW, CFG)
        self.assertTrue(c2["auth_ok"], c2)
        self.assertFalse(c2["auth_failed"], c2)
        # idle-down proves nothing about auth
        c3 = w.classify(idle_sample(), NOW, CFG)
        self.assertFalse(c3["auth_ok"], c3)
        self.assertFalse(c3["auth_failed"], c3)

    def test_first_auth_restart_allowed_then_escalate_not_loop(self):
        c = w.classify(self.auth_sample(), NOW, CFG)
        d = w.decide({"consecutive_failures": 1, "auth_restarts": 0}, c, NOW, CFG)
        self.assertEqual(d["action"], "restart", d)
        d = w.decide({"consecutive_failures": 1, "auth_restarts": 1}, c, NOW, CFG)
        self.assertEqual(d["action"], "escalate", d)
        self.assertEqual(d["reason"], "auth_failed_needs_relogin", d)
        d = w.decide({"consecutive_failures": 5, "auth_restarts": 1,
                      "escalated": True}, c, NOW, CFG)
        self.assertEqual(d["action"], "none", d)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class Fix5TimingEvents(unittest.TestCase):
    def test_group_stage_events(self):
        ev = [{"stage": "telegram_recv", "message_id": 1, "at": 0},
              {"stage": "daemon_ack", "message_id": 1, "at": 1},
              {"stage": "telegram_sent", "message_id": 1, "at": 12},
              {"stage": "telegram_recv", "message_id": 2, "at": 0}]
        s = w.timing_summary(w.group_timing_events(ev))
        self.assertEqual(s["count"], 1)
        self.assertEqual(s["median_s"], 12)
        self.assertEqual(s["lost"], 1)


class WedgeGuardRestart(unittest.TestCase):
    """2026-12-16 wedge: watchdog detected the crash but systemctl restart
    was denied (non-root, polkit) and the failure still burned the full
    cooldown, so recovery waited on a human."""

    def test_default_restart_uses_sudo_and_checks_returncode(self):
        calls = []

        class R:
            returncode = 1

        orig = w.subprocess.run
        w.subprocess.run = lambda cmd, **kw: (calls.append(cmd), R())[1]
        try:
            ok = w._default_restart(
                {"muse_service": "muse-mcp@example-bot.service",
                 "daemon_service": "telegram-daemon@example-bot.service"}, {"restart_use_sudo": True})
        finally:
            w.subprocess.run = orig
        self.assertFalse(ok)
        self.assertEqual(calls[0][:3], ["sudo", "-n", "systemctl"])

    def test_default_restart_no_sudo_polkit_path(self):
        # Default (and explicit false): plain systemctl restart, relying
        # on the polkit allowlist rule, never sudo.
        for cfg in ({}, {"restart_use_sudo": False}, {"restart_use_sudo": "false"}):
            calls = []
            class R:
                returncode = 0
            orig = w.subprocess.run
            w.subprocess.run = lambda cmd, **kw: (calls.append(cmd), R())[1]
            try:
                ok = w._default_restart(
                    {"muse_service": "muse-mcp@example-bot.service",
                     "daemon_service": "telegram-daemon@example-bot.service"}, cfg)
            finally:
                w.subprocess.run = orig
            self.assertTrue(ok)
            self.assertEqual(calls[0][:2], ["systemctl", "restart"])
            self.assertNotIn("sudo", calls[0])

    def test_failed_restart_command_short_cooldown_and_escalates(self):
        cfg = dict(CFG, dry_run=False, bots=[{"name": "example-bot"}],
                   state_file=None, history_file="", escalation_file="")
        bad = lambda bot, c: sample(status={"muse_ok": False},
                                    shim={"loggedIn": False, "composerReady": False})
        state = {"example-bot": {"consecutive_failures": 1}}
        # run_once persists via cfg state_file only; seed through a temp file
        with tempfile.TemporaryDirectory() as td:
            cfg["state_file"] = os.path.join(td, "state.json")
            cfg["escalation_file"] = os.path.join(td, "esc.jsonl")
            with open(cfg["state_file"], "w") as fh:
                json.dump(state, fh)
            r = w.run_once(cfg, now=NOW, restart_fn=lambda b, c: False,
                           fetch_fn=bad)[0]
            self.assertEqual(r["action"], "restart")
            self.assertFalse(r["restart_attempted"])
            self.assertLessEqual(r["cooldown_until"] - NOW, 120)
            self.assertTrue(os.path.exists(cfg["escalation_file"]))
