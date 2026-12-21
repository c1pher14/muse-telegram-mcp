// Outbox durability + adoption safety tests (reliability audit round 1).
// app.js publishes window.MiniApp; load in a vm sandbox with stub
// window/localStorage, same pattern as test_approval_details.mjs.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

function loadMiniApp({ testFlag = false, storageThrows = false } = {}) {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  const store = new Map()
  const sandbox = {
    window: { addEventListener() {} },
    console,
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => {
        if (storageThrows) throw new Error('QuotaExceededError')
        store.set(k, String(v))
      },
      removeItem: (k) => store.delete(k),
    },
  }
  if (testFlag) sandbox.window.__MINIAPP_TEST__ = true
  vm.createContext(sandbox)
  vm.runInContext(code, sandbox, { filename: appPath })
  return { MiniApp: sandbox.window.MiniApp, store }
}

test('session-token test hook is not published in the live WebView', () => {
  const { MiniApp } = loadMiniApp()
  assert.equal(MiniApp.__setSessionToken, undefined)
})

test('session-token test hook available when harness opts in', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  assert.equal(typeof MiniApp.__setSessionToken, 'function')
})

test('trimPending drops oldest sent first, never unsent while sent exists', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  const list = []
  // 5 unsent at the front (oldest), then 20 sent: slice(-20) would
  // have dropped all 5 unsent records.
  for (let i = 0; i < 5; i++) list.push({ id: 'u' + i, text: 'x', status: 'failed', ts: i })
  for (let i = 0; i < 20; i++) list.push({ id: 's' + i, text: 'x', status: 'sent', ts: 10 + i })
  const kept = MiniApp.trimPending(list)
  assert.equal(kept.length, 20)
  for (let i = 0; i < 5; i++) assert.ok(kept.some((r) => r.id === 'u' + i), 'u' + i + ' kept')
})

test('trimPending keeps sending over failed when all unsent', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  const list = []
  for (let i = 0; i < 15; i++) list.push({ id: 'f' + i, text: 'x', status: 'failed', ts: i })
  for (let i = 0; i < 10; i++) list.push({ id: 'g' + i, text: 'x', status: 'sending', ts: 20 + i })
  const kept = MiniApp.trimPending(list)
  assert.equal(kept.length, 20)
  for (let i = 0; i < 10; i++) assert.ok(kept.some((r) => r.id === 'g' + i))
})

test('writePendingSync reports persistence failure instead of swallowing', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true, storageThrows: true })
  const ok = MiniApp.writePendingSync([{ id: 'a', text: 'hi', status: 'sending', ts: 1 }])
  assert.equal(ok, false)
})

test('writePendingSync returns true and round-trips when storage works', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  const ok = MiniApp.writePendingSync([{ id: 'a', text: 'hi', status: 'sending', ts: Date.now() }])
  assert.equal(ok, true)
  const back = MiniApp.readPendingSync()
  assert.equal(back.length, 1)
  assert.equal(back[0].id, 'a')
})

test('pendingEchoed does not retire new send against old identical message', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  const rec = { id: 'p1', text: 'ok', status: 'sending', echoBaseline: 1 }
  const oldOnly = [{ role: 'user', text: 'ok' }, { role: 'assistant', text: 'sure' }]
  assert.equal(MiniApp.pendingEchoed(rec, oldOnly), false)
  const landed = oldOnly.concat([{ role: 'user', text: 'ok' }])
  assert.equal(MiniApp.pendingEchoed(rec, landed), true)
})

test('pendingEchoed legacy record without baseline keeps old behavior', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  assert.equal(MiniApp.pendingEchoed({ text: 'hi' }, [{ role: 'user', text: 'hi' }]), true)
  assert.equal(MiniApp.pendingEchoed({ text: 'hi' }, [{ role: 'assistant', text: 'hi' }]), false)
})

test('dedupeAgainstDom keeps legitimate repeat-text copies', () => {
  const { MiniApp } = loadMiniApp({ testFlag: true })
  const node = (role, text) => ({ dataset: { msgRole: role, msgText: text }, className: 'msg ' + role, textContent: text })
  const container = {
    querySelectorAll: (sel) => sel === '[data-msg-key]' ? [] : [node('user', 'ok')],
  }
  const incoming = [{ role: 'user', text: 'ok' }, { role: 'user', text: 'ok' }]
  const kept = MiniApp.dedupeAgainstDom(container, incoming)
  assert.equal(kept.length, 1)
})

test('replace render captures scroll intent before wiping container', () => {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  const capture = code.indexOf('replaceWasNearBottom = isNearBottom()')
  const wipe = code.indexOf('container.replaceChildren()', capture)
  assert.ok(capture > 0 && wipe > capture,
    'scroll intent must be captured before replaceChildren resets scrollTop')
  assert.ok(code.includes('else if (replace && replaceWasNearBottom) scrollToBottom()'))
})

test('stale cache paints within 24h and switch path does not await reconcile', () => {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  assert.ok(code.includes('entry.stale = Date.now() - entry.updatedAt > THREAD_CACHE_TTL_MS'))
  assert.ok(code.includes('if (Date.now() - entry.updatedAt > PERSIST_CACHE_TTL_MS)'))
  const open = code.slice(code.indexOf('async function openThread'), code.indexOf('tryReattachStream().catch', code.indexOf('async function openThread')))
  assert.ok(!open.includes('await persistLastThread()'))
  assert.ok(!open.includes('await refreshThreadReplace'))
  const init = code.slice(code.indexOf('async function init()'))
  assert.ok(init.indexOf('paintCachedBoot()') < init.indexOf('loadBotNames().then'))
})

test('scroll intent captured before append mutations', () => {
  const appPath = path.join(path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'app.js')
  const code = readFileSync(appPath, 'utf8')
  assert.ok(code.includes('function shouldStickToBottom()'))
  assert.ok(code.includes('const appendWasNearBottom = shouldStickToBottom()'))
  assert.ok(code.includes('const stick = shouldStickToBottom()'))
  assert.ok(!code.includes('if (isNearBottom()) scrollToBottom()'))
})
