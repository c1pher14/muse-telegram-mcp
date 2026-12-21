import assert from 'node:assert'
import { prewarmDriver } from './muse-openai-shim.mjs'

let calls = 0
const ok = await prewarmDriver({ listChats: async () => { calls++; return [] } }, () => {})
assert.equal(ok, true); assert.equal(calls, 1)
const bad = await prewarmDriver(
  { listChats: async () => { throw new Error('cold fail') } }, () => {})
assert.equal(bad, false) // failure is reported, never thrown into listen path
console.log('test_shim_prewarm: all assertions passed')
