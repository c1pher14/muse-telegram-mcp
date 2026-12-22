#!/usr/bin/env node
/**
 * muse-openai-shim.mjs
 * ------------------------------------------------------------------
 * OpenAI-compatible HTTP shim over the Muse browser driver.
 *
 *   GET  /v1/models              -> model list
 *   POST /v1/chat/completions    -> OpenAI chat completions (stream + non-stream)
 *   GET  /health                 -> browser/login state
 *
 * Why a shim: Muse has no OpenAI-compatible API (encrypted Noise WebSocket),
 * so we translate OpenAI requests into a prompt sent via muse-driver, then
 * translate the reply back into OpenAI JSON / SSE.
 *
 * Patterns (SSE chunk shape, /v1 error objects, stream headers) mirror
 * Chat2API's deepseek-stream.ts + routes/chat.ts.
 *
 * Streaming is real: chatStream() reports incremental DOM text, which we
 * re-emit as OpenAI deltas (first token appears when Muse starts answering).
 *
 * Prompt-injected tool calling (experimental): if `tools` are supplied, their
 * schemas are embedded in the prompt and Muse is asked to answer with either
 * normal text or {"tool_calls":[{"name","arguments"}]}; the latter is parsed
 * into OpenAI tool_calls.
 * ------------------------------------------------------------------
 */
import http from 'node:http'
import { driver, normalizeChatTarget } from './muse-driver.mjs'

const PORT = Number(process.env.MUSE_SHIM_PORT || 8787)
const HOST = process.env.MUSE_SHIM_HOST || '127.0.0.1'
const DEFAULT_TIMEOUT_MS = Number(process.env.MUSE_SHIM_TIMEOUT_MS || 240000)
const MODEL_IDS = (process.env.MUSE_SHIM_MODELS || 'muse-spark-1.3,muse-spark-1.3-contributor,muse')
  .split(',')
  .map((s) => s.trim())
  .filter(Boolean)

const log = (...a) => console.error('[muse-shim]', ...a)

// Client-supplied timeouts are untrusted: a huge x-muse-timeout-ms or
// timeout_sec used to hold a handler (and the driver's serial queue)
// open indefinitely. Clamp to 1 s..10 min.
const MAX_TIMEOUT_MS = 600000
const clampTimeoutMs = (ms, fallbackMs) => {
  const n = Number(ms)
  if (!Number.isFinite(n) || n <= 0) return fallbackMs
  return Math.min(Math.max(n, 1000), MAX_TIMEOUT_MS)
}

// Race a driver call against a deadline. Rejects with a TimeoutError so
// the caller can map it to 504 instead of hanging forever.
// The timer is cleared in .finally() once the race settles: without
// that, every call leaks a pending timer until it fires (120s+), which
// keeps a test process alive long after its last assertion.
const withTimeout = (promise, ms, label) => {
  let timer
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(Object.assign(new Error(`${label} timed out after ${ms}ms`), { code: 'TIMEOUT' })),
      ms,
    )
  })
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer))
}

// SECURITY (fullpass 2026-11-30, F7): the shim has no auth, so it must
// send NO Access-Control-Allow-Origin header at all. The old wildcard
// let ANY website loaded in a browser on this VM read the loopback API
// cross-origin and drive Muse (read chats, start turns). Nothing calls
// the shim cross-origin — the Mini App goes through :8443, the daemon
// and Node callers are loopback without CORS — so dropping the header
// breaks nothing. Non-loopback binding stays a loud warning: with no
// auth, the shim must never listen on a public interface.
const IS_LOOPBACK = HOST === '127.0.0.1' || HOST === '::1' || HOST === 'localhost'
const CORS_HEADERS = {}
if (!IS_LOOPBACK) log('WARNING: shim bound to non-loopback host', HOST, '- no auth on this server')
const rid = () => `chatcmpl-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
const now = () => Math.floor(Date.now() / 1000)
const approxTokens = (s) => Math.max(1, Math.ceil((s || '').length / 4))

// ---------------------------------------------------------------- prompt build

function textOf(content) {
  if (content == null) return ''
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .map((p) => (typeof p === 'string' ? p : p && (p.text ?? p.content ?? '')))
      .filter(Boolean)
      .join('\n')
  }
  return String(content)
}

function buildPrompt(body) {
  const messages = Array.isArray(body.messages) ? body.messages : []
  const system = messages.filter((m) => m.role === 'system').map((m) => textOf(m.content)).filter(Boolean).join('\n\n')

  // Send the latest user (or tool-result) message as a plain message. Roleplay-style
  // role markers ("### USER"/"### ASSISTANT") make Muse push back with "that's a fake
  // transcript", and Muse already keeps its own conversation thread.
  let userText = ''
  for (let i = messages.length - 1; i >= 0; i--) {
    const m = messages[i]
    if (m.role === 'user' || m.role === 'tool') { userText = textOf(m.content); break }
  }

  const parts = []
  if (system) parts.push(system)

  const tools = Array.isArray(body.tools) ? body.tools : []
  if (tools.length && body.tool_choice !== 'none') {
    const schemas = tools.map((t) => t.function || t).map((f) => ({
      name: f.name,
      description: f.description,
      parameters: f.parameters,
    }))
    parts.push(
      [
        'If the request needs a tool, reply with ONLY this JSON and nothing else:',
        '{"tool_calls":[{"name":"<tool name>","arguments":{ ... }}]}',
        'You are only DECIDING whether a tool call should be made — do NOT perform the action,',
        'do NOT browse, do NOT invent results. Otherwise reply normally. Tool schemas:',
        JSON.stringify(schemas),
      ].join('\n'),
    )
  }

  if (userText) parts.push(userText)
  return parts.join('\n\n').trim()
}

function parseToolCalls(text) {
  if (!text) return null
  const trimmed = text.trim()
  // Accept a bare JSON object or one inside a ```json fence.
  const fenced = trimmed.match(/```(?:json)?\s*([\s\S]*?)```/i)
  const candidate = (fenced ? fenced[1] : trimmed).trim()
  if (!candidate.startsWith('{') || !candidate.endsWith('}')) return null
  let obj
  try { obj = JSON.parse(candidate) } catch { return null }
  const calls = obj && (obj.tool_calls || obj.toolCalls)
  if (!Array.isArray(calls) || !calls.length) return null
  return calls
    .map((c, i) => {
      const name = c.name || c?.function?.name
      if (!name) return null
      const args = c.arguments ?? c?.function?.arguments ?? {}
      return {
        id: `call_${Date.now().toString(36)}${i}`,
        type: 'function',
        function: { name, arguments: typeof args === 'string' ? args : JSON.stringify(args) },
      }
    })
    .filter(Boolean)
}

// Collect attachments from an OpenAI-style request:
//   - body.files: ["C:\\img.png", "https://.../v.mp4", { url } | { path } | { buffer, name, mimeType }]
//   - message.content parts: { type: "image_url", image_url: { url } } | { type: "input_image", image_url }
//   - message.content parts: { type: "file", file: { file_url | file_data, filename, mime_type } }
function collectFiles(body) {
  const out = []
  if (Array.isArray(body.files)) for (const f of body.files) if (f) out.push(f)
  const messages = Array.isArray(body.messages) ? body.messages : []
  for (const m of messages) {
    if (!Array.isArray(m.content)) continue
    for (const part of m.content) {
      if (!part || typeof part === 'string') continue
      const t = part.type
      if ((t === 'image_url' || t === 'input_image') && part.image_url) {
        out.push({ url: typeof part.image_url === 'string' ? part.image_url : part.image_url.url })
      } else if (t === 'file' && part.file) {
        const f = part.file
        if (f.file_url) out.push({ url: f.file_url })
        else if (f.file_data) {
          const d = String(f.file_data)
          if (/^data:/i.test(d)) out.push({ url: d })
          else out.push({ buffer: d, name: f.filename || 'file', mimeType: f.mime_type || 'application/octet-stream' })
        }
      }
    }
  }
  return out
}

// ---------------------------------------------------------------- responses

const sseHeaders = (res) => {
  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache, no-transform',
    Connection: 'keep-alive',
    'X-Accel-Buffering': 'no',
    ...CORS_HEADERS,
  })
}
const chunk = (id, model, created, delta, finish = null, extra = null) =>
  `data: ${JSON.stringify({
    id, object: 'chat.completion.chunk', created, model,
    ...(extra || {}),
    choices: [{ index: 0, delta, finish_reason: finish }],
  })}\n\n`

// A freshly created Muse thread reports its URL as
// https://muse.ai/thread/<uuid>. Extract the URL + bare id, or null
// when the URL is not a real thread URL (bare app URL, empty, etc.).
export function newThreadInfo(threadUrl) {
  if (typeof threadUrl !== 'string') return null
  const m = threadUrl.match(/^https:\/\/muse\.ai\/thread\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:[/?#].*)?$/i)
  if (!m) return null
  return { new_thread_url: threadUrl, new_thread_id: m[1] }
}

function sendError(res, status, message, type = 'invalid_request_error', code = null, param = null) {
  const body = JSON.stringify({ error: { message, type, param, code } })
  if (res.headersSent) { try { res.end() } catch {} return }
  res.writeHead(status, { 'Content-Type': 'application/json', ...CORS_HEADERS })
  res.end(body)
}

// ---------------------------------------------------------------- handler

async function handleChat(req, res, body) {
  if (!body || typeof body !== 'object') return sendError(res, 400, 'Invalid request body')
  if (!body.model) return sendError(res, 400, 'Missing required field: model', 'invalid_request_error', null, 'model')
  if (!Array.isArray(body.messages) || !body.messages.length) {
    return sendError(res, 400, 'Missing required field: messages', 'invalid_request_error', null, 'messages')
  }

  const model = String(body.model)
  const id = rid()
  const created = now()
  const timeoutMs = clampTimeoutMs(Number(req.headers['x-muse-timeout-ms']) || DEFAULT_TIMEOUT_MS, DEFAULT_TIMEOUT_MS)
  // Default: continue the current Muse thread and rely on the full transcript we send.
  // Send header `x-muse-thread: new` to start a fresh thread instead.
  let newThread = req.headers['x-muse-thread'] === 'new'
  const prompt = buildPrompt(body)
  const wantTools = Array.isArray(body.tools) && body.tools.length > 0 && body.tool_choice !== 'none'
  const stream = body.stream === true
  const files = collectFiles(body)
  let chat = req.headers['x-muse-chat'] !== undefined ? req.headers['x-muse-chat'] : body.chat
  if (typeof chat === 'string') {
    const s = chat.trim()
    if (!s) chat = undefined
    else if (/^\d+$/.test(s)) chat = Number(s)
  }
  // /thread/new placeholder target = provision a new thread, never a
  // chat switch against the placeholder.
  ;({ chat, newThread } = normalizeChatTarget(chat, newThread))

  log(`chat model=${model} stream=${stream} tools=${wantTools} files=${files.length} target=${chat !== undefined ? chat : 'current'} newThread=${newThread} promptChars=${prompt.length}`)

  try {
    let finishReason = 'stop'
    if (stream) {
      sseHeaders(res)
      let closed = false
      res.on('close', () => { closed = true })
      const write = (s) => { if (!closed) { try { res.write(s) } catch { closed = true } } }
      write(chunk(id, model, created, { role: 'assistant', content: '' }))

      let turnResult = null
      if (wantTools) {
        // Buffer so we can decide tool_calls vs content before emitting.
        const r = await driver.chat(prompt, { timeoutMs, newThread, files, chat, onStart: () => write(`data: ${JSON.stringify({ phase: 'thinking' })}\n\n`) })
        turnResult = r
        if (r.error) {
          // Headers are already sent: a throw would just end the stream
          // and the client would see a truncated reply as complete.
          write(`data: ${JSON.stringify({ error: { message: r.error, type: 'api_error' } })}\n\n`)
          res.end()
          return
        }
        const calls = parseToolCalls(r.reply)
        if (calls && calls.length) {
          const deltas = calls.map((c, i) => ({
            index: i, id: c.id, type: 'function',
            function: { name: c.function.name, arguments: c.function.arguments },
          }))
          write(chunk(id, model, created, { tool_calls: deltas }))
          finishReason = 'tool_calls'
        } else {
          const s = r.reply || ''
          for (let i = 0; i < s.length; i += 60) write(chunk(id, model, created, { content: s.slice(i, i + 60) }))
        }
      } else {
        let emitted = ''
        const r = await driver.chatStream(prompt, {
          timeoutMs, newThread, files, chat,
          onStart: () => write(`data: ${JSON.stringify({ phase: 'thinking' })}\n\n`),
          onDelta: (full) => {
            const next = full.startsWith(emitted) ? full.slice(emitted.length) : full
            emitted = full
            if (next) write(chunk(id, model, created, { content: next }))
          },
        })
        turnResult = r
        if (r.error) {
          // A mid-stream error must not look like a clean finish: emit an
          // OpenAI error event instead of the stop chunk + [DONE], even
          // when some deltas already went out.
          write(`data: ${JSON.stringify({ error: { message: r.error, type: 'api_error' } })}\n\n`)
          res.end()
          return
        }
      }

      const newThreadExtra = newThread ? newThreadInfo(turnResult && turnResult.threadUrl) : null
      write(chunk(id, model, created, {}, finishReason, newThreadExtra))
      if (body.stream_options && body.stream_options.include_usage) {
        write(`data: ${JSON.stringify({
          id, object: 'chat.completion.chunk', created, model, choices: [],
          usage: { prompt_tokens: approxTokens(prompt), completion_tokens: 0, total_tokens: approxTokens(prompt) },
        })}\n\n`)
      }
      write('data: [DONE]\n\n')
      res.end()
      return
    }

    // Non-streaming
    const r = await driver.chat(prompt, { timeoutMs, newThread, files, chat })
    if (r.error && !r.reply) throw new Error(r.error)
    const calls = wantTools ? parseToolCalls(r.reply) : null

    // Multi-bubble fix (2026-11-18): driver.chat returns every reply
    // bubble in r.messages, but only r.reply (the LAST bubble) used to
    // reach the caller. Carry the whole bubble list so the daemon can
    // send each bubble as its own Telegram message. content stays the
    // last bubble for backward compat with other consumers.
    const bubbles = (Array.isArray(r.messages) ? r.messages : [])
      .map((s) => String(s || '').trim()).filter(Boolean)

    const message = calls && calls.length
      ? { role: 'assistant', content: null, tool_calls: calls }
      : { role: 'assistant', content: r.reply || '' }

    res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
    res.end(JSON.stringify({
      id, object: 'chat.completion', created, model,
      choices: [{ index: 0, message, finish_reason: calls && calls.length ? 'tool_calls' : 'stop' }],
      ...(bubbles.length > 1 ? { messages: bubbles } : {}),
      usage: {
        prompt_tokens: approxTokens(prompt),
        completion_tokens: approxTokens(r.reply),
        total_tokens: approxTokens(prompt) + approxTokens(r.reply),
      },
    }))
  } catch (err) {
    log('error:', err && err.message)
    sendError(res, 502, `Muse error: ${err && err.message ? err.message : String(err)}`, 'api_error')
  }
}

// ---------------------------------------------------------------- server

function readBody(req, limit = 8 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    let data = ''
    let settled = false
    const done = (fn, v) => { if (!settled) { settled = true; fn(v) } }
    req.on('data', (c) => {
      data += c
      if (data.length > limit) { done(reject, new Error('request body too large')); req.destroy() }
    })
    req.on('end', () => done(resolve, data))
    req.on('error', (e) => done(reject, e))
    // A client that disconnects mid-body never fires 'end': without these
    // the promise (and the handler) never settles. 'close' also fires
    // after a normal 'end', so the settled guard is what keeps it safe.
    req.on('aborted', () => done(reject, new Error('request aborted')))
    req.on('close', () => done(reject, new Error('request closed before body was complete')))
  })
}

function readBodyBuffer(req, limit = 1024 * 1024) {
  return new Promise((resolve, reject) => {
    let settled = false
    let size = 0
    const chunks = []
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      fn(value)
    }
    req.on('data', (chunk) => {
      size += chunk.length
      if (size > limit) {
        // Never destroy the socket here: the caller still has to send
        // the 413, and a destroyed socket turns it into ECONNRESET.
        // Stop storing (memory stays bounded) and reject; the settled
        // guard ignores the later 'end' while the rest drains.
        finish(reject, new Error('request body too large'))
        return
      }
      chunks.push(chunk)
    })
    req.on('end', () => finish(resolve, Buffer.concat(chunks)))
    req.on('aborted', () => finish(reject, new Error('request aborted')))
    req.on('close', () => finish(reject, new Error('request aborted')))
    req.on('error', (err) => finish(reject, err))
  })
}

export function pageSlice(items, limit, offset) {
  const list = Array.isArray(items) ? items : []
  const off = Number.isFinite(offset) && offset > 0 ? Math.floor(offset) : 0
  const lim = Number.isFinite(limit) && limit > 0 ? Math.min(Math.floor(limit), 100) : null
  const end = lim === null ? list.length : off + lim
  return list.slice(off, end)
}

export function parseMultipart(buffer, contentType) {
  const header = String(contentType || '')
  const boundaryMatch = /boundary=(?:"([^"]+)"|([^;]+))/i.exec(header)
  if (!boundaryMatch) return null
  const boundary = (boundaryMatch[1] || boundaryMatch[2] || '').trim()
  if (!boundary) return null
  const delimiter = Buffer.from('--' + boundary)
  const parts = []
  let index = buffer.indexOf(delimiter)
  if (index === -1) return null
  while (index !== -1) {
    let start = index + delimiter.length
    if (buffer[start] === 0x2d && buffer[start + 1] === 0x2d) break
    if (buffer[start] === 0x0d && buffer[start + 1] === 0x0a) start += 2
    else if (buffer[start] === 0x0a) start += 1
    const next = buffer.indexOf(delimiter, start)
    if (next === -1) throw new Error('malformed multipart body')
    parts.push(buffer.slice(start, next))
    index = next
  }
  for (const part of parts) {
    let headerEnd = part.indexOf('\r\n\r\n')
    let sepLen = 4
    if (headerEnd === -1) {
      headerEnd = part.indexOf('\n\n')
      sepLen = 2
    }
    if (headerEnd === -1) continue
    const rawHeaders = part.slice(0, headerEnd).toString('utf8')
    let body = part.slice(headerEnd + sepLen)
    if (body.length >= 2 && body[body.length - 2] === 0x0d && body[body.length - 1] === 0x0a) body = body.slice(0, -2)
    else if (body.length >= 1 && body[body.length - 1] === 0x0a) body = body.slice(0, -1)
    const headers = {}
    for (const line of rawHeaders.split(/\r?\n/)) {
      const colon = line.indexOf(':')
      if (colon === -1) continue
      headers[line.slice(0, colon).trim().toLowerCase()] = line.slice(colon + 1).trim()
    }
    const disposition = headers['content-disposition'] || ''
    if (!/form-data/i.test(disposition)) continue
    const nameMatch = /name=(?:"([^"]*)"|([^;]*))/i.exec(disposition)
    const name = nameMatch ? (nameMatch[1] !== undefined ? nameMatch[1] : nameMatch[2].trim()) : ''
    if (name !== 'file') continue
    const filenameMatch = /filename=(?:"([^"]*)"|([^;]*))/i.exec(disposition)
    const filename = filenameMatch ? (filenameMatch[1] !== undefined ? filenameMatch[1] : filenameMatch[2].trim()) : ''
    const mimeType = headers['content-type'] || 'application/octet-stream'
    return { name, filename, mimeType, buffer: body }
  }
  return null
}

/** Warm-standby pre-warm: launch the browser + render the sidebar at
 * shim start so the first turn never pays cold-start (measured 6.4s
 * chats read + 23.4s ack->reply on a cold canary, 2026-12-21).
 * Fire-and-forget: a pre-warm failure must never block listening;
 * the first real turn retries through the normal path. */
export async function prewarmDriver(drv = driver, logFn = log) {
  const t0 = Date.now()
  try {
    if (typeof drv.warmUp === 'function') {
      const st = await drv.warmUp()
      logFn(`pre-warm complete in ${Date.now() - t0}ms (browser warm, ` +
        `launch ${st.launchMs}ms goto ${st.gotoMs}ms ready ${st.ready} ${st.readyMs}ms)`)
    } else {
      await drv.listChats()
      logFn(`pre-warm complete in ${Date.now() - t0}ms (browser warm)`)
    }
    return true
  } catch (err) {
    logFn(`pre-warm failed after ${Date.now() - t0}ms: ${err && err.message}`)
    return false
  }
}

export function startShim({ port = PORT, host = HOST } = {}) {
  const server = http.createServer(async (req, res) => {
    const url = (req.url || '').split('?')[0]
    if (req.method === 'OPTIONS') {
      res.writeHead(204, {
        ...CORS_HEADERS,
        'Access-Control-Allow-Methods': 'GET,POST,OPTIONS',
        'Access-Control-Allow-Headers': '*',
      })
      return res.end()
    }

    try {
      if (req.method === 'GET' && (url === '/health' || url === '/' || url === '/v1/health')) {
        // /v1/health is an alias: some clients prefix every call with /v1.
        let st = { browserRunning: false, loggedIn: false }
        try { st = await driver.status() } catch {}
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify({ ok: true, shimAgeS: Math.round(process.uptime()), ...st, models: MODEL_IDS }))
      }

      if (req.method === 'POST' && url === '/v1/muse/recover') {
        // Wedged-tab/renderer recycle: reload, then relaunch preserving
        // the profile; escalate only a real auth failure after relaunch.
        const st = await driver.recover()
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(st))
      }

      if (req.method === 'GET' && url === '/v1/models') {
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify({
          object: 'list',
          data: MODEL_IDS.map((m) => ({ id: m, object: 'model', created: 0, owned_by: 'muse' })),
        }))
      }

      // Session reading (Muse chats): list chats, or read one chat (optionally opening it first).
      if (req.method === 'GET' && url === '/v1/muse/chats') {
        const params = new URL(req.url, 'http://localhost').searchParams
        const rawLimit = Number(params.get('limit'))
        const rawOffset = Number(params.get('offset'))
        const limit = Number.isFinite(rawLimit) && rawLimit > 0 ? Math.min(Math.floor(rawLimit), 100) : null
        const offset = Number.isFinite(rawOffset) && rawOffset > 0 ? Math.floor(rawOffset) : 0
        const data = await driver.listChats(params.get('query') || undefined)
        const all = Array.isArray(data) ? data : (data && Array.isArray(data.chats) ? data.chats : [])
        const base = data && !Array.isArray(data) ? data : {}
        const body = {
          ...base,
          chats: pageSlice(all, limit, offset),
          total: all.length,
          limit,
          offset,
        }
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(body))
      }

      if (req.method === 'GET' && url === '/v1/muse/chat') {
        const params = new URL(req.url, 'http://localhost').searchParams
        const target = params.get('target')
        const rawOffset = Number(params.get('offset'))
        const offset = Number.isFinite(rawOffset) && rawOffset > 0 ? Math.floor(rawOffset) : 0
        // perf-r7: first_page=1 asks the driver for the cheap first-page
        // read (paint from the DOM window, capped scroll sweep). Older
        // pages (offset > 0) always get the full sweep.
        const firstPage = params.get('first_page') === '1' || params.get('first_page') === 'true'
        // Round 3: combined open+read, one serial slot (see driver).
        // Prefetch requests are refused while the driver is busy so a
        // background warm can never queue ahead of / contend with a
        // user turn or foreground read.
        if (params.get('prefetch') === '1' && typeof driver.isIdle === 'function' && !driver.isIdle()) {
          res.writeHead(409, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify({ status: 'error', code: 'driver_busy' }))
        }
        const parsedTarget = target ? (/^\d+$/.test(target) ? Number(target) : target) : undefined
        const data = typeof driver.openAndReadChat === 'function'
          ? await driver.openAndReadChat(parsedTarget, Number(params.get('max')) || 100, offset, { firstPage })
          : await driver.readChat(Number(params.get('max')) || 100, offset, { firstPage })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      if (req.method === 'GET' && url === '/v1/muse/media') {
        const params = new URL(req.url, 'http://localhost').searchParams
        const target = params.get('target')
        const download = params.get('download') === '1' || params.get('download') === 'true'
        // Numeric targets are sidebar indexes — convert them the same way
        // the /v1/muse/chat endpoint does, or _openChat treats "2" as a
        // chat NAME and opens the wrong chat (media then comes back empty).
        const chat = target ? (/^\d+$/.test(target) ? Number(target) : target) : undefined
        const data = await driver.chatMedia(chat, { download, dir: params.get('dir') || undefined })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      if (req.method === 'GET' && url === '/v1/muse/attachment') {
        const params = new URL(req.url, 'http://localhost').searchParams
        const data = await driver.fetchAttachment(params.get('url') || '')
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      // Speech (voice): generate a voice clip with Muse's voice tool, save as MP3.
      if (req.method === 'POST' && url === '/v1/muse/speech') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        if (!body.text || !String(body.text).trim()) return sendError(res, 400, 'Missing required field: text')
        const data = await driver.generateSpeech(String(body.text), {
          voice: body.voice,
          speed: body.speed,
          timeoutMs: clampTimeoutMs((Number(body.timeout_sec) || 180) * 1000, 180000),
        })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      // Voice catalog: search Muse's 1,202-voice catalog.
      if (req.method === 'GET' && url === '/v1/muse/voices') {
        const params = new URL(req.url, 'http://localhost').searchParams
        const data = driver.listVoices({
          text: params.get('text') || undefined,
          gender: params.get('gender') || undefined,
          accent: params.get('accent') || undefined,
          tone: params.get('tone') || undefined,
          limit: params.get('limit') ? Number(params.get('limit')) : undefined,
        })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      // Image / video generation: prompt Muse, wait for the media card, download.
      if (req.method === 'POST' && url === '/v1/muse/image') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        if (!body.prompt || !String(body.prompt).trim()) return sendError(res, 400, 'Missing required field: prompt')
        const data = await driver.generateImage(String(body.prompt), {
          timeoutMs: clampTimeoutMs((Number(body.timeout_sec) || 180) * 1000, 180000),
        })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      if (req.method === 'POST' && url === '/v1/muse/video') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        if (!body.prompt || !String(body.prompt).trim()) return sendError(res, 400, 'Missing required field: prompt')
        const data = await driver.generateVideo(String(body.prompt), {
          timeoutMs: clampTimeoutMs((Number(body.timeout_sec) || 300) * 1000, 300000),
        })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      // Send / wait / read split (zohartito-style): send without waiting,
      // wait for the reply, or read only what is new since the last read.
      if (req.method === 'POST' && url === '/v1/muse/send') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        let newThread = req.headers['x-muse-thread'] === 'new' || body.new_thread === true
        let chat = req.headers['x-muse-chat'] !== undefined ? req.headers['x-muse-chat'] : body.chat
        if (typeof chat === 'string') {
          const s = chat.trim()
          if (!s) chat = undefined
          else if (/^\d+$/.test(s)) chat = Number(s)
        }
        ;({ chat, newThread } = normalizeChatTarget(chat, newThread))
        log(`send target=${chat !== undefined ? chat : 'current'} newThread=${newThread} promptChars=${(body.prompt || '').length}`)
        const data = await driver.send(body.prompt || '', { newThread, files: body.files, chat })
        log(`send landed=${data && data.threadUrl} target=${chat !== undefined ? chat : 'current'} newThread=${newThread}`)
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      if (req.method === 'POST' && url === '/v1/muse/wait') {
        const raw = await readBody(req)
        let body = {}
        try { body = JSON.parse(raw || '{}') } catch { body = {} }
        const data = await driver.waitForReply({ timeoutMs: clampTimeoutMs((Number(body.timeout_sec) || 240) * 1000, 240000) })
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify(data))
      }

      if (req.method === 'GET' && url === '/v1/muse/read') {
        // Bounded: the driver read used to hang unbounded (a turn holds
        // its queue up to 240 s), while the daemon gives up at 30 s and
        // /health stays green. 15 s, then 504 so the daemon can retry.
        try {
          const data = await withTimeout(driver.readDelta(), 15000, 'readDelta')
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify(data))
        } catch (err) {
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          throw err
        }
      }

      // Approvals: read the pending card, or approve/deny it.
      if (req.method === 'GET' && url === '/v1/muse/approval') {
        try {
          const data = await withTimeout(driver.getApproval(), 15000, 'getApproval')
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify(data))
        } catch (err) {
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          throw err
        }
      }

      // Approval details (2026-12-01 cards fix): the full request text,
      // including what hides behind the Review gateway on grouped cards
      // ("25 tasks need review"). The probe CLICKS Review, so it runs on
      // the driver's write queue and gets a 30 s budget (click + up to
      // ~4 s of dialog polling + close). It never clicks a decision
      // button. Callers must cache per approval text, not poll it.
      if (req.method === 'GET' && url === '/v1/muse/approval-details') {
        try {
          const data = await withTimeout(driver.getApprovalDetails(), 30000, 'getApprovalDetails')
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify(data))
        } catch (err) {
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          throw err
        }
      }

      if (req.method === 'POST' && url === '/v1/muse/decide') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        if (typeof body.approve !== 'boolean') return sendError(res, 400, 'Missing required field: approve (true/false)')
        if (body.always !== undefined && typeof body.always !== 'boolean') return sendError(res, 400, 'always must be true/false')
        if (body.always === true && body.approve !== true) return sendError(res, 400, 'always requires approve: true')
        try {
          const data = await driver.decideApproval(body.approve, { always: !!body.always })
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify(data))
        } catch (err) {
          // A decide failure is a client-state problem (no card, or no
          // matching button), not a server fault: 409 with the reason,
          // not a 500.
          return sendError(res, 409, err && err.message ? err.message : String(err), 'conflict')
        }
      }

      if (req.method === 'POST' && url === '/v1/muse/upload') {
        const contentType = String(req.headers['content-type'] || '')
        if (!contentType.toLowerCase().startsWith('multipart/form-data')) {
          return sendError(res, 400, 'multipart/form-data required')
        }
        let raw
        try {
          raw = await readBodyBuffer(req, 26 * 1024 * 1024)
        } catch (err) {
          if (err && /too large/i.test(err.message || '')) return sendError(res, 413, 'upload too large')
          return sendError(res, 400, err && err.message ? err.message : 'invalid upload body')
        }
        let part
        try {
          part = parseMultipart(raw, contentType)
        } catch (err) {
          return sendError(res, 400, err && err.message ? err.message : 'malformed multipart body')
        }
        if (!part) return sendError(res, 400, 'no file part in upload')
        const name = part.filename || 'file'
        log(`upload: ${name} (${part.buffer.length} bytes)`)
        try {
          const data = await withTimeout(driver.attachFiles([{ name, mimeType: part.mimeType, buffer: part.buffer }]), 120000, 'upload')
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify({ ok: true, count: data && data.count, name, bytes: part.buffer.length }))
        } catch (err) {
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          return sendError(res, 500, err && err.message ? err.message : 'upload failed')
        }
      }

      // Secure store fill: add one credential (site + username + password)
      // to Muse's Secure Store via the driver. Loopback-only shim, so the
      // password travels over localhost only. Never log the body, the
      // password, or the username; log only the site and the outcome.
      if (req.method === 'POST' && url === '/v1/muse/secure-store-fill') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        const { site, username, password } = body || {}
        const isFilled = (v) => typeof v === 'string' && v.trim().length > 0
        if (!isFilled(site) || !isFilled(username) || !isFilled(password)) {
          return sendError(res, 400, 'site, username and password are required')
        }
        try {
          const data = await withTimeout(
            driver.fillSecureStore({ site, username, password }),
            120000,
            'secure-store-fill',
          )
          console.log(`secure-store-fill ${site} -> ok`)
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify({ ok: true, site, username }))
        } catch (err) {
          console.log(`secure-store-fill ${site} -> error`)
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          return sendError(res, 500, err && err.message ? err.message : 'secure-store-fill failed')
        }
      }


      // Secure store delete: remove one credential (site + username) from
      // Muse's Secure Store via the driver (entry detail -> Delete).
      // Loopback-only shim. Never log the username; log only the site
      // and the outcome.
      if (req.method === 'POST' && url === '/v1/muse/secure-store-delete') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        const { site, username } = body || {}
        const isFilled = (v) => typeof v === 'string' && v.trim().length > 0
        if (!isFilled(site) || !isFilled(username)) {
          return sendError(res, 400, 'site and username are required')
        }
        try {
          const data = await withTimeout(
            driver.deleteSecureStore({ site, username }),
            120000,
            'secure-store-delete',
          )
          console.log(`secure-store-delete ${site} -> ok`)
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify({ ok: true, site, deleted: data.deleted, remaining: data.remaining }))
        } catch (err) {
          console.log(`secure-store-delete ${site} -> error`)
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          return sendError(res, 500, err && err.message ? err.message : 'secure-store-delete failed')
        }
      }

      // Secure store count: how many entries exist for a site (optionally
      // narrowed by username). Read-only probe for verification.
      if (req.method === 'POST' && url === '/v1/muse/secure-store-count') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        const { site, username } = body || {}
        if (typeof site !== 'string' || !site.trim()) {
          return sendError(res, 400, 'site is required')
        }
        try {
          const data = await withTimeout(
            driver.countSecureStoreEntries({ site, username }),
            120000,
            'secure-store-count',
          )
          res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
          return res.end(JSON.stringify({ ok: true, site, count: data.count }))
        } catch (err) {
          if (err && err.code === 'TIMEOUT') return sendError(res, 504, err.message, 'timeout')
          return sendError(res, 500, err && err.message ? err.message : 'secure-store-count failed')
        }
      }

      // On-demand browsers: close the Muse browser so the daemon can shut
      // it down after an idle timeout and save ~1.3 GB. The driver
      // relaunches lazily on the next prompt (requirePage -> launch), so a
      // close is safe at any time. The shim HTTP server itself keeps
      // running; only the Chrome process stops.
      if (req.method === 'POST' && url === '/v1/muse/close') {
        const r = await driver.close()
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify({ ok: true, closed: true, ...r }))
      }

      if (req.method === 'POST' && url === '/v1/muse/stop') {
        const r = await driver.stopTurn()
        res.writeHead(200, { 'Content-Type': 'application/json', ...CORS_HEADERS })
        return res.end(JSON.stringify({ ok: true, ...r }))
      }

      if (req.method === 'POST' && url === '/v1/chat/completions') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw || '{}') } catch { return sendError(res, 400, 'Invalid JSON body') }
        return handleChat(req, res, body)
      }

      sendError(res, 404, `Unknown route: ${req.method} ${url}`, 'invalid_request_error')
    } catch (err) {
      log('unhandled:', err && err.message)
      sendError(res, 500, String(err && err.message || err), 'internal_error')
    }
  })

  server.on('error', (err) => {
    // Without this, an EADDRINUSE at startup kills the process with an
    // unhandled error and no clear log line. Log it and exit so the
    // supervisor can restart (and the cause is visible in the log).
    log('server error:', err && err.message)
    process.exit(1)
  })
  server.listen(port, host, () => {
    log(`OpenAI shim listening on http://${host}:${port}/v1  (models: ${MODEL_IDS.join(', ')})`)
    if (['1', 'true', 'yes', 'on'].includes(
      String(process.env.MUSE_PREWARM || '').trim().toLowerCase())) {
      prewarmDriver()
    }
  })
  return server
}

const isMain = process.argv[1] && import.meta.url === new URL(`file://${process.argv[1].replace(/\\/g, '/')}`).href
if (isMain || process.argv.includes('--standalone')) {
  startShim()
}
