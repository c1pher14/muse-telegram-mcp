import assert from 'node:assert'
import { isPlaceholderThreadTarget, normalizeChatTarget } from './muse-driver.mjs'

const REAL = 'https://muse.ai/thread/11111111-1111-4111-8111-111111111111'
const PLACEHOLDER = 'https://muse.ai/thread/new'

// Placeholder targets are provisioning states, never chat-switch targets.
assert.equal(isPlaceholderThreadTarget(PLACEHOLDER), true)
assert.equal(isPlaceholderThreadTarget('https://muse.ai/thread/abc'), true)
assert.equal(isPlaceholderThreadTarget(REAL), false)
assert.equal(isPlaceholderThreadTarget(REAL + '?x=1'), false)
assert.equal(isPlaceholderThreadTarget('Some Chat Title'), false)
assert.equal(isPlaceholderThreadTarget(2), false)
assert.equal(isPlaceholderThreadTarget(undefined), false)

// Normalization: placeholder -> newThread, real/title/index untouched.
assert.deepEqual(normalizeChatTarget(PLACEHOLDER, false),
  { chat: undefined, newThread: true })
assert.deepEqual(normalizeChatTarget(REAL, false),
  { chat: REAL, newThread: false })
assert.deepEqual(normalizeChatTarget('Title', false),
  { chat: 'Title', newThread: false })
assert.deepEqual(normalizeChatTarget(undefined, true),
  { chat: undefined, newThread: true })

console.log('test_thread_placeholder: all assertions passed')
