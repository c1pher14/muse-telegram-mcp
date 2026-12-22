// Stale-paint fix: monotonic merge never deletes a reply.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

function loadMiniApp() {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  const sandbox = {
    window: { addEventListener() {}, __MINIAPP_TEST__: true },
    console,
    localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  }
  vm.createContext(sandbox)
  vm.runInContext(code, sandbox, { filename: appPath })
  return sandbox.window.MiniApp
}
const U = (t) => ({ role: 'user', text: t })
const A = (t) => ({ role: 'assistant', text: t })
const texts = (ms) => JSON.parse(JSON.stringify(ms.map((m) => m.role[0] + ':' + m.text)))

test('stale payload after reply: reply remains, ordering preserved', () => {
  const M = loadMiniApp()
  const local = [U('one'), A('reply1'), U('two'), A('reply2')]
  // Phone proof shape: stale page has both user sends, no replies.
  const stale = [U('one'), U('two')]
  assert.deepEqual(texts(M.mergeMonotonicMessages(local, stale)),
    ['u:one', 'a:reply1', 'u:two', 'a:reply2'])
  // Stale missing only newest reply.
  assert.deepEqual(texts(M.mergeMonotonicMessages(local, [U('one'), A('reply1'), U('two')])),
    ['u:one', 'a:reply1', 'u:two', 'a:reply2'])
})

test('switch away/back: stale then fresh converges correct', () => {
  const M = loadMiniApp()
  let cur = [U('one'), A('reply1')]
  cur = M.mergeMonotonicMessages(cur, [U('one')]) // stale on return
  assert.deepEqual(texts(cur), ['u:one', 'a:reply1'])
  cur = M.mergeMonotonicMessages(cur, [U('one'), A('reply1'), U('two'), A('reply2')]) // fresh
  assert.deepEqual(texts(cur), ['u:one', 'a:reply1', 'u:two', 'a:reply2'])
  // Idempotent: merging same payload again changes nothing.
  cur = M.mergeMonotonicMessages(cur, [U('one'), A('reply1'), U('two'), A('reply2')])
  assert.equal(cur.length, 4)
})

test('two sends + replies, repeats survive count-based', () => {
  const M = loadMiniApp()
  const local = [U('ok'), A('a1'), U('ok'), A('a2')]
  assert.deepEqual(texts(M.mergeMonotonicMessages(local, [U('ok'), U('ok')])),
    ['u:ok', 'a:a1', 'u:ok', 'a:a2'])
  // Fresh confirming streamed bubble (no ts locally, ts on server):
  const streamed = [U('q'), { role: 'assistant', text: 'ans' }]
  const fresh = [U('q'), { role: 'assistant', text: 'ans', ts: '2026-12-22T04:04:00Z' }]
  const merged = M.mergeMonotonicMessages(streamed, fresh)
  assert.equal(merged.length, 2)
  assert.equal(merged[1].ts, '2026-12-22T04:04:00Z')
})

test('cacheThreadReplace monotonic: stale overwrite keeps reply', () => {
  const M = loadMiniApp()
  M.cacheThreadReplace('Chat A', [U('one'), A('reply1'), U('two'), A('reply2')], {})
  const entry = M.cacheThreadReplace('Chat A', [U('one'), U('two')], {})
  assert.deepEqual(texts(entry.messages),
    ['u:one', 'a:reply1', 'u:two', 'a:reply2'])
})
