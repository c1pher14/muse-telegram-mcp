// test_fleet_usage.mjs — fleet_usage response shape.
// Run: node test_fleet_usage.mjs
import assert from 'node:assert/strict'
import { fleetUsageFromLive } from './fleet-usage.mjs'

const entry = (agent, status, pct) => ({
  agent, status, stale: status !== 'ok',
  fetched_at: '2026-12-16T01:10:51Z', weekly_used_pct: pct,
  weekly_resets: '2026-12-20T17:10:00-07:00',
  additional_used_pct: 18, additional_left: '1.6B', error: null,
  secret_should_not_leak: 'nope',
})

const live = {
  generated_at: '2026-12-16T01:15:07Z',
  sources: {
    muse_agents: {
      source: 'muse_agents', status: 'stale',
      data: {
        agents: {
          alpha: entry('alpha', 'ok', 47),
          beta: entry('beta', 'stale', 80),
          gamma: entry('gamma', 'missing', null),
        },
      },
    },
  },
}

const all = fleetUsageFromLive(live)
assert.equal(all.ok, true)
assert.deepEqual(Object.keys(all.agents).sort(), ['alpha', 'beta', 'gamma'])
assert.equal(all.agents.alpha.weekly_used_pct, 47)
assert.equal(all.agents.beta.stale, true)
assert.equal(all.agents.gamma.status, 'missing')
for (const e of Object.values(all.agents)) assert.equal('secret_should_not_leak' in e, false)

const one = fleetUsageFromLive(live, 'beta')
assert.equal(one.agent.weekly_used_pct, 80)

const unknown = fleetUsageFromLive(live, 'nobody')
assert.equal(unknown.ok, false)
assert.equal(unknown.error, 'unknown_agent')

const empty = fleetUsageFromLive({ generated_at: 'x', sources: {} })
assert.equal(empty.ok, false)
assert.equal(empty.error, 'fleet_usage_unavailable')

console.log('test_fleet_usage: all assertions passed')
