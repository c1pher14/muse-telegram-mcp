import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
const src = readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), 'muse-driver.mjs'), 'utf8')
test('framenavigated instrumentation logs op + navLock', () => {
  assert.match(src, /framenavigated/)
  assert.match(src, /nav url=.*op=.*navLock=/)
})
test('targeted send fast path skips busy loop + auth probe + stable baseline', () => {
  assert.match(src, /Fast targeted path/)
  assert.match(src, /if \(!wantUuid\) \{\s*const auth = await this\.checkAuth/)
  assert.match(src, /for \(let i = 0; !wantUuid && i < 10/)
})
test('attachment: byte cache at scrape, context.request for https, no evaluate fetch for https', () => {
  assert.match(src, /_cacheBlobMedia\(p, all\.flatMap/)
  assert.match(src, /this\.ctx\.request\.get\(u/)
  assert.match(src, /_attachmentCache\.get\(u\)/)
})
