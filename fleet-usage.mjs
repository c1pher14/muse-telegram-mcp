// fleet-usage.mjs — read-only per-agent Muse usage lookup.
//
// Reads the limits collector output file (env FLEET_USAGE_FILE), which
// carries a `muse_agents` source: one entry per agent with weekly %
// used, weekly reset, additional % used/left, fetched_at, and a
// status of ok | stale | missing | error plus a stale flag. Every
// known agent is always present in the result; missing/stale/error
// are reported as-is, never omitted and never filled with another
// agent's numbers. Numbers and timestamps only — no credentials.
import { readFileSync } from 'node:fs'

const FIELDS = [
  'agent', 'status', 'stale', 'fetched_at', 'weekly_used_pct',
  'weekly_resets', 'additional_used_pct', 'additional_left', 'error',
]

export function fleetUsageFromLive(live, agent) {
  const sources = live && typeof live === 'object' ? live.sources : null
  const env = sources && typeof sources === 'object' ? sources.muse_agents : null
  const agents = env && env.data && typeof env.data === 'object' ? env.data.agents : null
  if (!agents || typeof agents !== 'object' || Object.keys(agents).length === 0) {
    return {
      ok: false,
      error: 'fleet_usage_unavailable',
      message: 'collector has not published per-agent usage yet',
      generated_at: live && typeof live === 'object' ? live.generated_at ?? null : null,
    }
  }
  const clean = {}
  for (const [name, entry] of Object.entries(agents)) {
    if (!entry || typeof entry !== 'object') continue
    clean[name] = Object.fromEntries(FIELDS.map((k) => [k, entry[k] ?? null]))
  }
  if (agent) {
    const key = String(agent).trim().toLowerCase()
    if (!clean[key]) {
      return {
        ok: false,
        error: 'unknown_agent',
        message: `unknown agent: ${agent}`,
        known_agents: Object.keys(clean).sort(),
      }
    }
    return { ok: true, generated_at: live.generated_at ?? null, agent: clean[key] }
  }
  return { ok: true, generated_at: live.generated_at ?? null, agents: clean }
}

export function readFleetUsage(agent, file = process.env.FLEET_USAGE_FILE) {
  if (!file) {
    return {
      ok: false,
      error: 'fleet_usage_unconfigured',
      message: 'set FLEET_USAGE_FILE to the limits collector output file',
    }
  }
  let live
  try {
    live = JSON.parse(readFileSync(file, 'utf8'))
  } catch (err) {
    return { ok: false, error: 'limits_unavailable', message: `cannot read limits file: ${err.message}` }
  }
  return fleetUsageFromLive(live, agent)
}
