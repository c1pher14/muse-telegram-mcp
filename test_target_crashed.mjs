// Wedge guard: a crashed renderer target must be treated as dead.
import assert from 'node:assert'
import { isTargetDeadError } from './muse-driver.mjs'
assert.equal(isTargetDeadError(new Error('locator.count: Target crashed')), true)
assert.equal(isTargetDeadError(new Error('page.evaluate: Target crashed')), true)
assert.equal(isTargetDeadError(new Error('Target page, context or browser has been closed')), true)
assert.equal(isTargetDeadError(new Error('sidebar did not render')), false)
assert.equal(isTargetDeadError(null), false)
console.log('target-crashed tests OK')
