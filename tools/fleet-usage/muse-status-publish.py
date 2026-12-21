#!/usr/bin/env python3
"""Publish one agent's Muse usage as a small JSON file.

Runs `subscription-status status` on this agent's own runtime (each
agent has its own account), writes {agent, fetched_at, muse:{...}}
atomically, and optionally ferries it to a collector host as
<remote-dir>/muse-status/<agent>.json — one file per agent, so no
agent can overwrite another's numbers. Numbers and timestamps only;
no credentials, tokens, cookies, or account emails are published.

Usage:
  muse-status-publish.py --agent <name> [--out <path>] [--ferry]

Ferry configuration (env, no defaults baked in):
  FLEET_USAGE_FERRY_HOST   collector host
  FLEET_USAGE_FERRY_USER   ssh user on the collector host
  FLEET_USAGE_FERRY_DIR    collector directory (muse-status/ lives under it)
  FLEET_USAGE_FERRY_KEY    ssh identity file (optional)

Schedule it every 30 minutes (systemd timer or cron) so usage stays
fresh; consumers flag anything older than 2h as stale. See README.md.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


def fetch_subscription_status():
    try:
        result = subprocess.run(["subscription-status", "status"],
                                capture_output=True, text=True, timeout=30)
    except FileNotFoundError as exc:
        raise RuntimeError("subscription-status not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("subscription-status timed out") from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"subscription-status exited {result.returncode}: {result.stderr.strip()}")
    out = result.stdout
    m1 = re.search(r"Usage:\s*(\d+)% of free weekly limit", out)
    m2 = re.search(r"Weekly limit resets\s+([A-Z][a-z]{2}) (\d{1,2}) at "
                   r"(\d{1,2}):(\d{2}) (AM|PM) (MST|MDT)", out)
    m3 = re.search(r"Additional tokens:\s*(\d+)% used \(([^)]+) tokens left\)", out)
    if not (m1 and m2 and m3):
        missing = [name for name, m in
                   (("weekly usage", m1), ("weekly reset", m2),
                    ("additional tokens", m3)) if not m]
        raise RuntimeError("failed to parse: " + ", ".join(missing))
    hour = int(m2.group(3)) % 12 + (12 if m2.group(5) == "PM" else 0)
    denver = ZoneInfo("America/Denver")
    now = datetime.now(timezone.utc).astimezone(denver)
    candidate = datetime(now.year, MONTHS[m2.group(1)], int(m2.group(2)),
                         hour, int(m2.group(4)), tzinfo=denver)
    if now - candidate > timedelta(days=1):
        candidate = candidate.replace(year=now.year + 1)
    return {"weekly_used_pct": int(m1.group(1)),
            "weekly_resets": candidate.isoformat(),
            "additional_used_pct": int(m3.group(1)),
            "additional_left": m3.group(2)}


def write_atomic(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".muse-status-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ferry(path, agent):
    host = os.environ.get("FLEET_USAGE_FERRY_HOST")
    user = os.environ.get("FLEET_USAGE_FERRY_USER")
    remote_dir = os.environ.get("FLEET_USAGE_FERRY_DIR")
    if not (host and user and remote_dir):
        raise RuntimeError("ferry env not set: FLEET_USAGE_FERRY_HOST/USER/DIR")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", agent or ""):
        raise RuntimeError(f"unsafe agent name: {agent!r}")
    ssh_opts = ["-o", "ConnectTimeout=15"]
    key = os.environ.get("FLEET_USAGE_FERRY_KEY")
    if key:
        ssh_opts += ["-i", key]
    known_hosts = os.environ.get("FLEET_USAGE_FERRY_KNOWN_HOSTS")
    if known_hosts:
        ssh_opts += ["-o", f"UserKnownHostsFile={known_hosts}"]
    tmp_remote = f"/tmp/muse-status-{agent}.json"
    result = subprocess.run(["scp"] + ssh_opts + [path, f"{user}@{host}:{tmp_remote}"],
                            timeout=60, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"scp failed: {result.stderr.strip()}")
    remote = (f"mkdir -p {remote_dir}/muse-status && "
              f"mv {tmp_remote} {remote_dir}/muse-status/{agent}.json")
    result = subprocess.run(["ssh"] + ssh_opts + [f"{user}@{host}", remote],
                            timeout=60, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ssh mv failed: {result.stderr.strip()}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--agent", required=True,
                        help="this agent's name, e.g. the name consumers expect")
    parser.add_argument("--out", default="muse-status.json")
    parser.add_argument("--ferry", action="store_true",
                        help="scp the file to the collector (env-configured)")
    args = parser.parse_args()
    try:
        muse = fetch_subscription_status()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    payload = {"agent": args.agent,
               "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
               "muse": {"agent": args.agent, **muse}}
    try:
        write_atomic(args.out, payload)
        if args.ferry:
            ferry(args.out, args.agent)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
