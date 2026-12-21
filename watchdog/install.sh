#!/usr/bin/env bash
# Install / restore the approval-block watchdog on a server.
#
# Idempotent: safe to re-run. Restores from this repo checkout:
#   watchdog/approval-block-watch.py           -> $WATCH_DIR (0700)
#   watchdog/approval-block-watch.{service,timer} -> /etc/systemd/system/
#   mcp/shim_decide.py (if present in the repo) -> $MCP_DIR/
#     (optional always-allow auto-approve import; the watch still notifies
#     without it, and shim_decide.py is stdlib-only so a single-file copy
#     is a complete restore)
#   mcp/bots_registry.py -> $MCP_DIR/ (canonical BOTS_JSON normalization;
#     stdlib-only, single-file copy; without it the watch falls back to
#     a minimal legacy parse)
# Then daemon-reload, enable --now the timer, and run one manual pass.
#
# Usage (on the server, as a user with passwordless sudo):
#   watchdog/install.sh [REPO_ROOT]
# REPO_ROOT defaults to the parent of this script's directory, so both of
# these work:
#   ./watchdog/install.sh                 (from a repo checkout)
#   /tmp/approval-watch-restore/watchdog/install.sh /tmp/approval-watch-restore
#
# Paths come from the environment (defaults shown):
#   WATCH_DIR      install dir for the watchdog script
#                  (default /opt/approval-block-watch)
#   MCP_DIR        install dir for shim_decide.py (default /opt/muse-mcp)
#   BOT_TOKEN_FILE bot token file the watchdog reads to DM the owner
#                  (no default — without it the watch runs but cannot DM)
#   APPROVE_SCRIPT approve-button helper script
#                  (no default — without it DMs go out without the button)
# The watchdog itself also needs OWNER_CHAT_ID and BOTS_JSON in its
# environment (see watchdog/approval-block-watch.py); set those in the
# service unit's Environment= lines or an EnvironmentFile.
#
# Does NOT restore (live-only, NOT in this repo):
#   $BOT_TOKEN_FILE            (bot token — secret)
#   $APPROVE_SCRIPT            (approve-button helper)
#   the bots' own Muse shims (see BOTS_JSON in approval-block-watch.py)
# Without the token the watch still runs and probes, but cannot DM the
# owner; without the helper it DMs without the approve button; with the
# shims down each probe just logs "approval read failed" and keeps the
# throttle record. All three degrade gracefully — the watch logs the gap
# in the journal instead of crashing. A server rebuild therefore needs
# the token + helper restored by their owners before DMs/buttons work
# again; the watch itself is back as soon as this script runs.
#
# The state file is never touched: a fresh install starts with no state
# file (fine — the first run creates it), and a re-install keeps any
# existing throttle records.
set -euo pipefail

REPO_ROOT="${1:-$(cd "$(dirname "$0")/.." && pwd)}"
WATCH_DIR="${WATCH_DIR:-/opt/approval-block-watch}"
MCP_DIR="${MCP_DIR:-/opt/muse-mcp}"
BOT_TOKEN_FILE="${BOT_TOKEN_FILE:-}"
APPROVE_SCRIPT="${APPROVE_SCRIPT:-}"

fail() { echo "install.sh: ERROR: $*" >&2; exit 1; }

[ -f "$REPO_ROOT/watchdog/approval-block-watch.py" ] \
  || fail "watchdog script not found under $REPO_ROOT"
[ -f "$REPO_ROOT/watchdog/approval-block-watch.service" ] \
  || fail "service unit not found under $REPO_ROOT"
[ -f "$REPO_ROOT/watchdog/approval-block-watch.timer" ] \
  || fail "timer unit not found under $REPO_ROOT"

mkdir -p "$WATCH_DIR" "$MCP_DIR"

python3 -m py_compile "$REPO_ROOT/watchdog/approval-block-watch.py" \
  || fail "watchdog script does not compile"

cp "$REPO_ROOT/watchdog/approval-block-watch.py" \
  "$WATCH_DIR/approval-block-watch.py"
chmod 700 "$WATCH_DIR/approval-block-watch.py"

if [ -f "$REPO_ROOT/mcp/bots_registry.py" ]; then
  cp "$REPO_ROOT/mcp/bots_registry.py" "$MCP_DIR/bots_registry.py"
  chmod 644 "$MCP_DIR/bots_registry.py"
  echo "install.sh: restored bots_registry.py (canonical BOTS_JSON)"
fi

if [ -f "$REPO_ROOT/mcp/shim_decide.py" ]; then
  cp "$REPO_ROOT/mcp/shim_decide.py" "$MCP_DIR/shim_decide.py"
  chmod 644 "$MCP_DIR/shim_decide.py"
  echo "install.sh: restored shim_decide.py (always-allow auto-approve)"
else
  echo "install.sh: NOTE: no mcp/shim_decide.py in repo — auto-approve stays off"
fi

sudo cp "$REPO_ROOT/watchdog/approval-block-watch.service" \
         "$REPO_ROOT/watchdog/approval-block-watch.timer" \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now approval-block-watch.timer

# Verify: timer active, and one manual pass exits clean.
systemctl is-active --quiet approval-block-watch.timer \
  || fail "timer is not active after enable"
sudo systemctl start approval-block-watch.service \
  || fail "manual watch run failed (see journalctl -u approval-block-watch.service)"
if journalctl -u approval-block-watch.service --since '2 minutes ago' \
     --no-pager 2>/dev/null | grep -qi 'traceback'; then
  fail "manual watch run logged a traceback (see journalctl -u approval-block-watch.service)"
fi

echo "install.sh: OK — approval-block-watch.py installed, timer active"
if [ -n "$BOT_TOKEN_FILE" ] && [ -f "$BOT_TOKEN_FILE" ]; then
  echo "install.sh: bot token present — DMs will work"
else
  echo "install.sh: WARNING: no bot token file set/found (BOT_TOKEN_FILE=${BOT_TOKEN_FILE:-unset}) — watch runs but cannot DM until the token is restored"
fi
if [ -n "$APPROVE_SCRIPT" ] && [ -x "$APPROVE_SCRIPT" ]; then
  echo "install.sh: approve-button helper present"
else
  echo "install.sh: WARNING: no approve-button helper set/found (APPROVE_SCRIPT=${APPROVE_SCRIPT:-unset}) — DMs go out without the button until it is restored"
fi
systemctl status approval-block-watch.timer --no-pager | head -5
