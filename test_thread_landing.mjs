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

// --- submitOnTargetThread: navigation away mid-send recovers ---
import { submitOnTargetThread } from './muse-driver.mjs'
{
  // Attempt 1 lands target then page moves to main during typing;
  // attempt 2 re-opens target. Submit only ever on target.
  let url = TARGET
  let submits = 0
  const r = await submitOnTargetThread({
    targetUuid: UUID, getUrl: () => url,
    prepare: async (attempt) => { url = attempt === 1 ? MAIN : TARGET },
    submit: async () => { submits++; assert.equal(url, TARGET) },
  })
  assert.equal(r.attempt, 2)
  assert.equal(submits, 1)
}
{
  // Stuck-busy prepare error (reload forbidden) retries, then submits.
  let url = TARGET
  let submits = 0
  const r = await submitOnTargetThread({
    targetUuid: UUID, getUrl: () => url,
    prepare: async (attempt) => {
      if (attempt === 1) throw new Error('composer aria-busy stuck at true — refusing reload')
    },
    submit: async () => { submits++ },
  })
  assert.equal(r.attempt, 2)
  assert.equal(submits, 1)
}
{
  // Page never returns to target: bounded, submit never called.
  let submits = 0
  await assert.rejects(
    submitOnTargetThread({
      targetUuid: UUID, getUrl: () => MAIN,
      prepare: async () => {},
      submit: async () => { submits++ },
      attempts: 3,
    }),
    /refusing to submit ambient/,
  )
  assert.equal(submits, 0)
}
{
  // Non-retryable prepare error (auth) fails loud, no retry.
  let prepares = 0
  await assert.rejects(
    submitOnTargetThread({
      targetUuid: UUID, getUrl: () => TARGET,
      prepare: async () => { prepares++; throw new Error('not logged in') },
      submit: async () => {},
    }),
    /not logged in/,
  )
  assert.equal(prepares, 1)
}
console.log('test_thread_landing submit-retry: all assertions passed')

// Relay/approval reads during a locked send never navigate/relaunch.
{
  const { driver } = await import('./muse-driver.mjs')
  driver._navLock = 1
  try {
    await assert.rejects(driver._readDelta(), /deferred: send in progress/)
    await assert.rejects(driver._getApproval(), /deferred: send in progress/)
    const rec = await driver.recover()
    assert.equal(rec.action, 'deferred_send_in_progress')
  } finally {
    driver._navLock = 0
  }
}
console.log('test_thread_landing nav-lock: all assertions passed')
