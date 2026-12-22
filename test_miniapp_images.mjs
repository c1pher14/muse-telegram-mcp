import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'
function loadMiniApp(){const p=path.join(path.dirname(fileURLToPath(import.meta.url)),'mcp','tg_miniapp','app.js');const sb={window:{addEventListener(){},__MINIAPP_TEST__:true},console,URL,URLSearchParams,localStorage:{getItem:()=>null,setItem(){},removeItem(){}}};vm.createContext(sb);vm.runInContext(readFileSync(p,'utf8'),sb,{filename:p});return sb.window.MiniApp}
test('fixture attachment renders proxied inline, never dead uuid',()=>{
  const M=loadMiniApp(); M.__setSessionToken('tok')
  const url='https://muse.ai/api/attachments/11111111-1111-4111-8111-111111111111.png'
  assert.equal(M.isImageUrl(url),true)
  assert.equal(M.isImageUrl('blob:https://muse.ai/abc'),true)
  assert.match(M.attachmentProxyUrl(url),/^\/tg-attachment\?token=tok&bot=&url=https%3A/)
  assert.equal(M.friendlyMediaLabel('https://muse.ai/x/11111111-1111-4111-8111-111111111111'),'Attachment')
  assert.equal(M.MINIAPP_BUILD,'20261222-miniapp4')
})
