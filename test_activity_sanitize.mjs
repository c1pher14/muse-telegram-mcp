import assert from 'node:assert'
import { sanitizeActivity } from './muse-driver.mjs'

const out = sanitizeActivity([
  'Browsing https://example.com/secret now',
  'Reading /home/user/private/file.txt',
  'dup', 'dup', 'fourth', '',
])
assert.ok(!out.join(' ').includes('example.com'))
assert.ok(!out.join(' ').includes('/home/user'))
assert.ok(out.length <= 3)
assert.deepEqual(sanitizeActivity(null), [])
assert.deepEqual(sanitizeActivity(['  Searching  ']), ['Searching'])
console.log('activity sanitize OK')
