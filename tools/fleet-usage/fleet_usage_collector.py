#!/usr/bin/env python3
"""Merge per-agent muse-status files into a limits output file.

Reads <status-dir>/<agent>.json for every configured agent and writes
a `muse_agents` source into the limits JSON (preserving other
sources). Every configured agent is always present: ok | stale
(older than 2h) | missing | error. A file whose agent field does not
match its file name is an error — one agent's numbers are never shown
under another agent's name. Atomic write; numbers/timestamps only.

Config (env):
  FLEET_USAGE_AGENTS     comma-separated agent names (required)
  FLEET_USAGE_STATUS_DIR directory holding <agent>.json files
  FLEET_USAGE_FILE       limits output file to update
"""
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

STALE_AFTER = timedelta(hours=2)


def _parse_iso(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _num(x):
    if isinstance(x, bool):
        return None
    if isinstance(x, (int, float)):
        return x
    if isinstance(x, str):
        try:
            return float(x)
        except ValueError:
            return None
    return None


def agent_entry(agent, status_dir: Path, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    base = {"agent": agent, "status": "missing", "stale": True,
            "fetched_at": None, "weekly_used_pct": None,
            "weekly_resets": None, "additional_used_pct": None,
            "additional_left": None,
            "error": "not yet reported — publisher pending"}
    path = status_dir / f"{agent}.json"
    if not path.exists():
        return base
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {**base, "status": "error", "error": f"unparseable {exc}"}
    if not isinstance(payload, dict):
        return {**base, "status": "error", "error": "unparseable muse file"}
    muse = payload.get("muse") if isinstance(payload.get("muse"), dict) else payload
    claimed = muse.get("agent", payload.get("agent"))
    if claimed != agent:
        return {**base, "status": "error",
                "error": f"agent mismatch: file for {agent} claims {claimed!r}"}
    weekly = _num(muse.get("weekly_used_pct", muse.get("usage_pct")))
    additional = _num(muse.get("additional_used_pct", muse.get("additional_pct")))
    resets = muse.get("weekly_resets", muse.get("resets_at"))
    left = muse.get("additional_left")
    if weekly is None or additional is None or not resets or left is None:
        return {**base, "status": "error", "error": "unparseable muse usage fields"}
    fetched_dt = _parse_iso(payload.get("fetched_at"))
    stale = fetched_dt is None or (now - fetched_dt > STALE_AFTER)
    return {"agent": agent, "status": "stale" if stale else "ok",
            "stale": stale, "fetched_at": payload.get("fetched_at"),
            "weekly_used_pct": int(weekly), "weekly_resets": str(resets),
            "additional_used_pct": int(additional),
            "additional_left": str(left), "error": None}


def collect(agents, status_dir: Path, now=None) -> dict:
    entries = {a: agent_entry(a, status_dir, now) for a in agents}
    statuses = [e["status"] for e in entries.values()]
    status = ("ok" if all(s == "ok" for s in statuses)
              else "stale" if any(s in ("ok", "stale") for s in statuses)
              else "error")
    return {"source": "muse_agents", "status": status,
            "fetched_at": (now or datetime.now(timezone.utc)).isoformat().replace("+00:00", "Z"),
            "data": {"agents": entries,
                     "stale_after_hours": STALE_AFTER.total_seconds() / 3600},
            "error": None, "note": None}


def main() -> int:
    agents = [a.strip() for a in os.environ.get("FLEET_USAGE_AGENTS", "").split(",") if a.strip()]
    status_dir = Path(os.environ.get("FLEET_USAGE_STATUS_DIR", "muse-status"))
    out_file = Path(os.environ.get("FLEET_USAGE_FILE", "limits-live.json"))
    if not agents:
        print("error: FLEET_USAGE_AGENTS not set", file=sys.stderr)
        return 1
    live = {}
    if out_file.exists():
        try:
            live = json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            live = {}
    if not isinstance(live, dict):
        live = {}
    sources = live.get("sources") if isinstance(live.get("sources"), dict) else {}
    sources["muse_agents"] = collect(agents, status_dir)
    live["sources"] = sources
    live["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out_file.parent), prefix=".limits-live.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(live, f, indent=2)
            f.write("\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, out_file)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print("muse_agents=" + sources["muse_agents"]["status"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
