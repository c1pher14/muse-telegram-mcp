import assert from 'node:assert'
import {
  ensureLandedThread, targetThreadUuid, threadUuidFromUrl,
} from './muse-driver.mjs'

const UUID = '11111111-1111-4111-8111-111111111111'
const TARGET = `https://muse.ai/thread/${UUID}`
const MAIN = 'https://muse.ai/'
const noSleep = async () => {}

assert.equal(threadUuidFromUrl(TARGET), UUID)
assert.equal(threadUuidFromUrl(MAIN), null)
assert.equal(threadUuidFromUrl('https://muse.ai/thread/new'), null)
assert.equal(targetThreadUuid(UUID.toUpperCase()), UUID)
assert.equal(targetThreadUuid(TARGET + '?x=1'), UUID)
assert.equal(targetThreadUuid('Some Title'), null)

// Switch lands on main every time: bounded retries, then fail loud.
// The caller must never submit in this state.
{
  let navs = 0
  await assert.rejects(
    ensureLandedThread({
      targetUuid: UUID, getUrl: () => MAIN,
      navigate: async () => { navs++ },
      attempts: 3, waitMs: 0, sleepFn: noSleep,
    }),
    /landed on wrong thread.*refusing to submit ambient/,
  )
  assert.equal(navs, 2)
}

// Switch lands on target: resolves with landed URL, no retry nav.
{
  let navs = 0
  const landed = await ensureLandedThread({
    targetUuid: UUID, getUrl: () => TARGET,
    navigate: async () => { navs++ },
    attempts: 3, waitMs: 0, sleepFn: noSleep,
  })
  assert.equal(landed, TARGET)
  assert.equal(navs, 0)
}

// Slow navigation: main first, target after a few polls — waits.
{
  let polls = 0
  const landed = await ensureLandedThread({
    targetUuid: UUID,
    getUrl: () => (++polls >= 4 ? TARGET : MAIN),
    navigate: async () => { throw new Error('must not retry') },
    attempts: 3, waitMs: 5000, pollMs: 1, sleepFn: noSleep,
  })
  assert.equal(landed, TARGET)
}

// Redirect to main, sidebar-click retry lands target.
{
  let url = MAIN
  const landed = await ensureLandedThread({
    targetUuid: UUID, getUrl: () => url,
    navigate: async () => { url = TARGET },
    attempts: 3, waitMs: 0, sleepFn: noSleep,
  })
  assert.equal(landed, TARGET)
}

// Wrong real thread is also a mismatch, not a pass.
await assert.rejects(
  ensureLandedThread({
    targetUuid: UUID,
    getUrl: () => 'https://muse.ai/thread/22222222-2222-4222-8222-222222222222',
    attempts: 1, waitMs: 0, sleepFn: noSleep,
  }),
  /wrong thread/,
)

console.log('test_thread_landing: all assertions passed')
