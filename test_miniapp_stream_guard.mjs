// Phone-proof round: stream bound to chat, wrong-chat render guard,
// 401 reauth, build stamp cache-bust.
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
    localStorage: {
      getItem: () => null, setItem: () => {}, removeItem: () => {},
    },
  }
  vm.createContext(sandbox)
  vm.runInContext(code, sandbox, { filename: appPath })
  return sandbox.window.MiniApp
}

test('stream renders only in its own chat', () => {
  const M = loadMiniApp()
  M.__setStreamBinding('Greet the chat owner', '')
  M.__setCurrentChat('Greet the chat owner', 'Greet the chat owner')
  assert.equal(M.streamRenderAllowed(), true)
  // Switch away: reply must not render into the other chat.
  M.__setCurrentChat('Some other chat', 'Some other chat')
  assert.equal(M.streamRenderAllowed(), false)
  // Switch back: allowed again (buffered text repaints).
  M.__setCurrentChat('Greet the chat owner', 'Greet the chat owner')
  assert.equal(M.streamRenderAllowed(), true)
})

test('unbound stream (new chat) renders', () => {
  const M = loadMiniApp()
  M.__setStreamBinding(null, '')
  M.__setCurrentChat(null, 'New chat')
  assert.equal(M.streamRenderAllowed(), true)
})

test('build stamp bumped for cache-bust', () => {
  const M = loadMiniApp()
  assert.equal(M.MINIAPP_BUILD, '20261222-miniapp5')
  const idx = readFileSync(path.join(
    path.dirname(fileURLToPath(import.meta.url)),
    'mcp', 'tg_miniapp', 'index.html'), 'utf8')
  assert.match(idx, /app\.js\?v=20261222-miniapp5/)
})
