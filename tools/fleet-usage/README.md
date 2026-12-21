# Fleet usage publisher

Per-agent Muse usage, published on a timer and queryable by any
agent at any time. Each agent has its own Muse account, so each agent
publishes its own numbers; a collector merges them and every consumer
sees all agents with per-agent freshness.

## How it fits together

1. **Publisher** (`muse-status-publish.py`, this directory) runs on each
   agent's own runtime every 30 minutes. It reads that agent's own
   `subscription-status`, writes a small JSON file atomically, and
   ferries it to the collector as `muse-status/<agent>.json` — one
   file per agent, so no agent can overwrite another's numbers.
   Numbers and timestamps only: no credentials, tokens, cookies, or
   account emails.
2. **Collector** (on the collector host) reads every
   `muse-status/<agent>.json` for its configured agent list and
   publishes a `muse_agents` source in its limits output file. Every
   configured agent is always present: `ok`, `stale` (older than 2h),
   `missing` (never reported), or `error` (malformed, or the file's
   agent field does not match the file name). Missing/stale/error are
   shown as-is — never silently absent, never filled with another
   agent's numbers.
3. **Lookup**: the `fleet_usage` MCP tool (see `fleet-usage.mjs`)
   reads the collector output (`FLEET_USAGE_FILE`) and returns all
   agents, or one named agent, with the same numbers and
   freshness/stale flags. Read-only.

## Install (per agent)

Copy `muse-status-publish.py` to the agent's runtime, set the ferry
environment for your collector host, and schedule it every 30 minutes:

```bash
export FLEET_USAGE_FERRY_HOST=<collector-host>
export FLEET_USAGE_FERRY_USER=<ssh-user>
export FLEET_USAGE_FERRY_DIR=<collector-dir>
# export FLEET_USAGE_FERRY_KEY=<ssh-identity-file>   # if needed

python3 muse-status-publish.py --agent <your-agent-name> --ferry
cat muse-status.json   # sanity: your numbers, fresh fetched_at
```

Cron variant:

```
*/30 * * * * FLEET_USAGE_FERRY_HOST=<collector-host> FLEET_USAGE_FERRY_USER=<ssh-user> FLEET_USAGE_FERRY_DIR=<collector-dir> /usr/bin/python3 /path/to/muse-status-publish.py --agent <your-agent-name> --ferry
```

A systemd oneshot service + 30-minute timer works the same way. Note
that on some runtimes `/etc/systemd/system` does not survive a
restart — keep the package directory as the source of truth and
re-install the units after a restart, or use the runtime's own
scheduler.

## Published shape

```json
{
  "agent": "<name>",
  "fetched_at": "2026-12-16T01:24:23.698820Z",
  "muse": {
    "agent": "<name>",
    "weekly_used_pct": 47,
    "weekly_resets": "2026-12-20T17:10:00-07:00",
    "additional_used_pct": 18,
    "additional_left": "1.6B"
  }
}
```
