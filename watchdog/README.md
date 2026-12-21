# Approval-block watchdog

Checks every bot's Muse shim for a pending approval. A pending approval
blocks that bot's Muse from answering ANY new messages, so a bot can go
silent for hours while the owner has no idea why. When a bot is blocked,
this sends the owner a DM from the watchdog bot explaining the block,
plus a fresh one-time Web App approval button (from that bot) so the
owner can push it through.

## Files

- `approval-block-watch.py` — the watchdog (runs on the server, see Install).
  Includes the 2026-12-01 throttle fix: a failed approval read (timeout,
  shim down) must NEVER clear the throttle record — only 3 consecutive
  clean "no approval" reads do (`CLEAR_STREAK_TO_FORGET = 3`). Before
  the fix, one 10 s timeout wiped the 15-min re-notify throttle and the
  next run re-notified (~10-min storm cadence instead of 15-min).
- `approval-block-watch.service` / `approval-block-watch.timer` — systemd
  units: run every 5 min (`OnCalendar=*:0/5`), oneshot, as the service
  user (edit `User=` in the unit to match your setup).
- `tests/test_watchdog_throttle.py` — unit tests for the throttle fix
  (error keeps the record, 3 clean clears forget it, pending resets the
  streak). Run from the repo root:
  `python3 watchdog/tests/test_watchdog_throttle.py`
  The tests stub `shim_decide` and the Telegram sends, and use a throwaway
  state file in /tmp — they never touch live state or send real DMs.

## Configuration

All of it comes from the environment — nothing server-specific is
hardcoded:

- `OWNER_CHAT_ID` (required, no default) — the owner's Telegram chat ID
  the watchdog DMs when a bot is blocked.
- `BOTS_JSON` / `BOTS_JSON_FILE` — the canonical bot registry
  (`mcp/bots.example.json`): `{"<bot-id>": {"display_name": ...,
  "shim_port": <shim port>, ...}, ...}` — the same value every other
  consumer reads. This watchdog's legacy `{"port": ..., "name": ...}`
  entries still parse (normalized by `mcp/bots_registry.py`; point
  `SHIM_DECIDE_DIR` or `MCP_DIR` at the directory holding it).
  Defaults to a single example bot (`example-bot`, port 8791).
  A registry entry with no shim port is skipped, not fatal.
- `BOT_TOKEN_FILE` — file holding the watchdog bot's Telegram token
  (no default; without it the watch runs and probes but cannot DM).
- `SEND_APPROVE_SCRIPT` — approve-button helper script (no default;
  without it DMs go out without the button).
- `APPROVAL_BLOCK_STATE_FILE` — state file path
  (default `approval-block-state.json`, mode 0600, created by the
  script; `{}` when nothing is pending/throttled).
- `SHIM_DECIDE_DIR` — directory holding the optional `shim_decide`
  module for always-allow auto-approve (guarded — if the import fails,
  auto-approve simply stays off and the watchdog still notifies).

Set these in the service unit (`Environment=` lines or an
`EnvironmentFile=`) so the timer runs have them.

## Install (generic)

- Script: `$WATCH_DIR/approval-block-watch.py` (mode 0700;
  default `WATCH_DIR=/opt/approval-block-watch`)
- State: `$APPROVAL_BLOCK_STATE_FILE` (mode 0600)
- Units: `/etc/systemd/system/approval-block-watch.{service,timer}`
- Check it: `systemctl status approval-block-watch.timer`,
  `journalctl -u approval-block-watch.service --since '1 hour ago'`
- Dependencies (live-only, NOT in this repo): the optional always-allow
  auto-approve import `shim_decide` (see `SHIM_DECIDE_DIR` above); the
  approve-button helper (`SEND_APPROVE_SCRIPT`); the watchdog bot's
  token (`BOT_TOKEN_FILE`). The repo copy of `shim_decide` lives at
  `mcp/shim_decide.py`.

## Install / restore (for a server rebuild)

```sh
sudo cp watchdog/approval-block-watch.py "$WATCH_DIR/"
sudo chmod 700 "$WATCH_DIR/approval-block-watch.py"
sudo cp watchdog/approval-block-watch.service watchdog/approval-block-watch.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now approval-block-watch.timer
systemctl status approval-block-watch.timer
```

Or run the installer from a repo checkout — it does all of the above,
plus restores `mcp/shim_decide.py` and verifies with one manual pass.
Paths and the token/helper locations come from the environment (see the
header of `install.sh`):

```sh
watchdog/install.sh
```

State file note: a fresh install starts with no state file, which is
fine — the first run creates it. Do NOT copy a stale state file from a
backup unless you want its throttle records (a record suppresses
re-notify for 15 min for that approval digest).

## Server-rebuild resilience (2026-12-01)

A server replacement wipes the script, the units and the timer, so the watch
used to silently disappear. It is now self-healing:

- **Installer:** `watchdog/install.sh` (in this repo) reinstalls the
  script, both units, the timer and `mcp/shim_decide.py` from the repo,
  then verifies with one manual run. Idempotent — safe to re-run.
- **Recovery hook:** a watchdog on another host (polls every 5 min,
  which survives a rebuild of this server) checks the script, units
  and timer over SSH and reinstalls from a fresh repo clone when any of
  them is missing or broken. Same shape as a trading-bot watchdog
  (hook + poll + repair from the canonical repo copy + wake only on
  repair failure). It also handles a rotated server host key after a rebuild
  (drops the stale `known_hosts` entry, retries once) and stays silent
  while the server is unreachable until 6 consecutive failed polls (~30 min).
- **What recovery cannot restore:** the watchdog bot's token
  (`BOT_TOKEN_FILE` — a secret, not in this repo)
  and the approve-button helper
  (`SEND_APPROVE_SCRIPT`). After a rebuild the watch
  runs and probes, but DMs need the token restored by its owner; the
  watch logs the gap in the journal instead of crashing.
- **Proven 2026-12-01:** live test — timer disabled, units deleted,
  script + state moved aside, then the hook reinstalled everything from
  a fresh clone and the timer fired cleanly again.

## History

- Live-only until 2026-12-01: the script existed only on the server.
- 2026-12-01 ~16:53 UTC: throttle fix applied live via patch script
  (tri-state `probe_approval()`, `note_clear()` streak of 3).
- 2026-12-01: committed here with the fix, plus units and tests.

## Browser-MCP watchdog restart authorization (least privilege)

browser_mcp_watchdog.py restarts a wedged bot with a plain
systemctl restart by default: no sudo, no root. That only works if a
polkit rule grants the watchdog user the restart verb on exactly the
guarded units. Install the generalized template
browser-mcp-watchdog.polkit.rules.example: replace the placeholder
user and unit list with your watchdog User= and the muse_service /
daemon_service units from your config, copy it to
/etc/polkit-1/rules.d/50-browser-mcp-watchdog.rules (root-owned, 0644).
polkit picks it up automatically.

Verify as the watchdog user, without sudo: restarting a listed unit
succeeds; restarting an unlisted unit, or any other verb (stop,
start), is denied. Without the rule the watchdog fails loud (real
return code, short retry cooldown, escalation) instead of claiming a
restart the OS refused.

restart_use_sudo: true in the watchdog config is an explicit opt-in
fallback for hosts where polkit rules cannot be deployed. It requires a
passwordless sudo grant and is broader than the polkit rule; prefer the
rule.
