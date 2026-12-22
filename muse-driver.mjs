/**
 * muse-driver.mjs
 * ------------------------------------------------------------------
 * Browser driver for Meta Muse (https://muse.ai) — the "Hatch" agent VM.
 *
 * WHY THIS EXISTS
 *   Muse chat is NOT a REST/SSE API. It is an RPC gateway over an
 *   *encrypted* WebSocket ("noise" transport: X25519 + HKDF + AES-GCM),
 *   with Ed25519-signed auth_token/notary_token in the WS URL. See
 *   https://hatch.metaaivm.com/v1/noise and methods like chat.stream.
 *
 *   Rather than reimplementing the Noise handshake (phase 2), this driver
 *   drives the REAL client in a real Chrome so the app performs all crypto
 *   itself. It then reads the rendered assistant reply from the DOM.
 *
 * SELECTORS (harvested from the captured client JS / HAR)
 *   composer root : [data-hatch-composer-root]
 *   editor        : [data-lexical-editor="true"]   (Lexical contenteditable)
 *   send          : Enter key (analytics event "composer_enter_key")
 *   streaming     : [data-testid="hatch-composer-stop-button"]
 *   messages      : [data-message-item] (data-message-role = user|assistant)
 *   error         : [data-testid="assistant-response-error-notice"]
 *   auth check    : POST /api/auth/check  -> { ok, viewer_id, access_token }
 * ------------------------------------------------------------------
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { createHash } from 'node:crypto'
import { buildSpeechPrompt, cleanForSpeech, searchVoices, AUDIO_CARD_SELECTOR, DEFAULT_VOICE, DEFAULT_SPEED } from './muse-speech.mjs'
import { IMAGE_CARD_SELECTOR, VIDEO_CARD_SELECTOR, VIDEO_ENABLED, detectImageType, detectVideoType } from './muse-media.mjs'
import { APPROVAL_CARD_SELECTOR, APPROVAL_STACK_SELECTOR, DENY_LABELS, APPROVE_LABELS, decideApprovalInPage, readApprovalDetailsInPage, summarizeApprovalCard, deriveApprovalTitle, stripApprovalButtonLines } from './muse-approvals.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

export const SELECTORS = {
  composerRoot: '[data-hatch-composer-root]',
  editor: '[data-lexical-editor="true"], [data-hatch-composer-root] textarea, [data-hatch-composer-prehydration-input], [data-hatch-composer-root] [contenteditable="true"]',
  stopButton: '[data-testid="hatch-composer-stop-button"]',
  actionSlot: '[data-hatch-composer-action-slot]',
  fileInput: '[data-hatch-composer-root] input[type="file"]',
  attachButton: '[data-hatch-composer-root] button[aria-label="Attach file"]',
  message: '[data-message-item]',
  threadRow: '[data-testid="hatch-thread-row"]',
  assistant: '[data-message-item][data-message-role="assistant"]',
  user: '[data-message-item][data-message-role="user"]',
  errorNotice: '[data-testid="assistant-response-error-notice"]',
  approvalStack: '[data-hatch-composer-approval-stack]',
  approvalCard: '[data-testid="hatch-inline-approval-card"]',
  // Secure store (Settings -> Secure store -> Add). Selectors harvested
  // live 2026-11-24 from the Muse Web UI; the three form inputs have no
  // name/id/testid, so they are selected by aria-label only.
  dockMore: '[data-testid="hatch-dock-more"]',
  secureStoreAddOpen: 'button[data-pel-click="settings_secure_storage_add_open_click"]',
  secureStoreAddSubmit: 'button[data-pel-click="settings_secure_storage_add_submit_click"]',
  secureStoreAddCancel: 'button[data-pel-click="settings_secure_storage_add_cancel_click"]',
  secureStoreEntrySite: '[data-slot="secure-storage-website-identity"]',
  // Entry detail view (click an entry row to open it). Verified live 2026-11-30.
  secureStoreEdit: 'button[data-pel-click="settings_secure_storage_edit_click"]',
  secureStoreDelete: 'button[data-pel-click="settings_secure_storage_delete_click"]',
  secureStoreUrlInput: 'input[aria-label="URL"]',
  secureStoreUsernameInput: 'input[aria-label="Username"]',
  secureStorePasswordInput: 'input[aria-label="Password"]',
}

const APP_URL = process.env.MUSE_URL || 'https://muse.ai/'
// Origin for same-host checks. Defensive: a malformed MUSE_URL must not
// break module load; fall back to the default host.
let APP_ORIGIN = 'https://muse.ai'
try { APP_ORIGIN = new URL(APP_URL).origin } catch { /* keep default */ }
const PROFILE_DIR =
  process.env.MUSE_PROFILE_DIR || path.join(__dirname, '.muse-profile')
const HEADLESS = process.env.MUSE_HEADLESS === '1'
const CHANNEL = process.env.MUSE_CHANNEL || 'chrome'
const EXECUTABLE_PATH = process.env.MUSE_EXECUTABLE_PATH || null
const LAUNCH_TIMEOUT = Number(process.env.MUSE_LAUNCH_TIMEOUT_MS || 60000)
// Streaming: only surface text that has been stable this long, so we never emit
// a mid-generation "skeleton" that Muse later rewrites (which would duplicate in
// an append-only SSE stream).
const STREAM_QUIET_MS = Number(process.env.MUSE_STREAM_QUIET_MS || 600)

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

// Digest of a prompt/user-message text, mirroring the daemon's text_digest
// (sha256 of the trimmed UTF-8 text). Used to attribute a reply to the
// prompt that produced it.
export function messageWindow(all, max, offset) {
  const list = Array.isArray(all) ? all : []
  const n = max === undefined || max === null ? NaN : Number(max)
  const size = Number.isNaN(n) ? 100 : Math.floor(n)
  if (size <= 0) return []
  const o = Number(offset)
  const off = Number.isFinite(o) && o > 0 ? Math.floor(o) : 0
  const end = list.length - off
  if (end <= 0) return []
  return list.slice(Math.max(0, end - size), end)
}

// A sidebar row's innerText carries the thread title PLUS a volatile
// last-active relative time on its own line, e.g. "Telegram 14h",
// "Main chat just now", "ServiceTitan – Jobs & Scheduling 21h" (all seen
// live 2026-12-01). The old cleaner only collapsed whitespace, so the
// time got glued onto the title with a space — and a relative time must
// never become (part of) a title. It also broke title-based identity:
// a saved target "Telegram 14h" stops matching once the suffix ticks to
// "15h" or drops, so openChat throws `no chat matching "Telegram 14h"`
// and the thread "cannot be found". Strip one trailing relative-time
// token (looped, so stacked suffixes go too). Deliberately NOT stripped:
// bare dates ("Dec 1") — no evidence the sidebar renders them, and a
// real title could end in a date. Edge case, accepted: a genuine title
// ending in e.g. "2h" loses that token; no real thread is named like a
// timestamp, and a volatile title breaks restore/open for every thread
// it touches. Keep in sync with stripRelativeTimeSuffix in
// tg_miniapp/app.js and _strip_relative_time in tg_stream.py.
export const RELATIVE_TIME_SUFFIX_RE = /(?:^|\s+)(?:just now|\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)|Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|\d{1,2}:\d{2}\s*(?:[AP]M)?)\s*$/i

export function stripRelativeTimeSuffix(raw) {
  let t = String(raw || '')
  for (let i = 0; i < 3; i++) {
    const next = t.replace(RELATIVE_TIME_SUFFIX_RE, '').trim()
    if (next === t) break
    t = next
  }
  return t
}

// Clean a sidebar thread title: collapse whitespace, strip the trailing
// "More thread actions" / "Unread updates" noise the UI appends, and
// strip a trailing volatile relative time (see above).
// Pure + exported for tests. NOTE: this cannot be referenced inside a
// Playwright evaluateAll callback (page context) — _listChats inlines the
// same chain there, and re-cleans every row with this function on the
// Node side, so the two can never drift apart in what listChats returns.
export function cleanThreadTitle(raw) {
  let t = String(raw || '').replace(/\s+/g, ' ').trim()
  t = t.replace(/\s*More thread actions\s*$/i, '').trim()
  t = t.replace(/\s*Unread updates\s*$/i, '').trim()
  // The noise strips above can expose a trailing relative time
  // ("Title 14h Unread updates" -> "Title 14h"), so strip the time last.
  t = stripRelativeTimeSuffix(t)
  return t
}

// A provisioning turn starts on https://muse.ai/thread/new; only
// /thread/<uuid> is a real thread. A placeholder target must be treated
// as "new thread", never chat-switch-confirmed against (live
// 2026-12-21: persisted /thread/new mapping -> HTTP 500
// 'chat switch did not confirm'). Pure + exported for tests.
export const REAL_THREAD_URL_RE = /^https?:\/\/[^/]+\/thread\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:[/?#].*)?$/i
export function isPlaceholderThreadTarget(target) {
  return typeof target === 'string' && target.includes('/thread/')
    && !REAL_THREAD_URL_RE.test(target.trim())
}
export function normalizeChatTarget(chat, newThread = false) {
  if (isPlaceholderThreadTarget(chat)) return { chat: undefined, newThread: true }
  return { chat, newThread: !!newThread }
}

const THREAD_UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i
export function threadUuidFromUrl(url) {
  const m = String(url || '').match(new RegExp(`/thread/(${THREAD_UUID_RE.source})(?:[/?#]|$)`, 'i'))
  return m ? m[1].toLowerCase() : null
}
export function targetThreadUuid(target) {
  if (typeof target !== 'string') return null
  const s = target.trim()
  if (new RegExp(`^${THREAD_UUID_RE.source}$`, 'i').test(s)) return s.toLowerCase()
  return threadUuidFromUrl(s)
}

/**
 * Strict landed-thread guard for UUID-targeted turns.
 *
 * Live 2026-12-21: goto(/thread/<uuid>) redirected to main
 * (https://muse.ai/), the old verify accepted ANY URL change, the
 * composer was ready on main, and voice+text prompts were submitted
 * ambient into main chat. A targeted turn may only proceed when the
 * landed URL's thread UUID equals the target UUID. Poll (slow SPA
 * navigation/redirect-back), retry navigation bounded times, then
 * fail loud — never submit into whatever thread happens to be open.
 * Pure orchestration over getUrl/navigate so tests can drive fakes.
 */
export async function ensureLandedThread({
  targetUuid, getUrl, navigate, attempts = 3, waitMs = 4000,
  pollMs = 150, sleepFn = sleep, onAttempt = null,
} = {}) {
  const want = String(targetUuid || '').toLowerCase()
  if (!want) throw new Error('ensureLandedThread called without a target thread UUID')
  let landed = null
  for (let attempt = 0; attempt < attempts; attempt++) {
    const deadline = Date.now() + waitMs
    while (true) {
      try { landed = getUrl() } catch { landed = null }
      if (threadUuidFromUrl(landed) === want) return landed
      if (Date.now() >= deadline) break
      await sleepFn(pollMs)
    }
    if (onAttempt) onAttempt({ attempt: attempt + 1, landed, targetUuid: want })
    if (attempt < attempts - 1 && navigate) await navigate(attempt + 1)
  }
  throw new Error(
    `chat switch landed on wrong thread: target ${want}, landed ${landed || '(unknown)'} — refusing to submit ambient`,
  )
}

/**
 * Bounded verify-retry for a targeted submit (live 2026-12-22: send
 * landed on the dedicated thread, then the page moved to main during
 * the baseline/typing window — waitForComposer's stuck-busy reload
 * redirects /thread/<uuid> to main). prepare() runs open+baseline+
 * type; if the landed thread no longer matches before Enter, retry
 * prepare() (re-open, re-baseline, retype) up to attempts, then fail
 * loud. submit() is only ever called on the verified target.
 */
export async function submitOnTargetThread({
  targetUuid, getUrl, prepare, submit, attempts = 3, onRetry = null,
} = {}) {
  const want = String(targetUuid || '').toLowerCase()
  if (!want) throw new Error('submitOnTargetThread called without a target thread UUID')
  let landed = null
  for (let attempt = 1; attempt <= attempts; attempt++) {
    let prepared
    try {
      prepared = await prepare(attempt)
    } catch (e) {
      // Stuck-composer / moved-off-target during prepare is retryable:
      // re-opening the target is the recovery (reload is forbidden —
      // it redirects to main). Anything else fails loud immediately.
      try { landed = getUrl() } catch { landed = null }
      const retryable = threadUuidFromUrl(landed) !== want
        || /aria-busy stuck|wrong thread|refusing to submit ambient/i.test(String((e && e.message) || e))
      if (!retryable || attempt === attempts) throw e
      if (onRetry) onRetry({ attempt, landed, targetUuid: want, error: e })
      continue
    }
    try { landed = getUrl() } catch { landed = null }
    if (threadUuidFromUrl(landed) === want) {
      await submit(prepared)
      return { attempt, landed, prepared }
    }
    if (onRetry) onRetry({ attempt, landed, targetUuid: want })
  }
  throw new Error(
    `chat switch landed on wrong thread before submit: target ${want}, landed ${landed || '(unknown)'} — refusing to submit ambient`,
  )
}

export const promptDigest = (text) => {
  let t = String(text || '').trim()
  // Strip trailing reaction/emoji + whitespace runs: the app renders
  // reactions (e.g. a trailing "\n\n👍") inside the message element, so
  // innerText carries them and the digest of a shim-sent prompt then
  // never matches its DOM text (seen live 2026-11-20: a 29k-char reply
  // was skipped by the relay as browser-origin). Applied here, it
  // normalises both sides (sent prompt and DOM text), so digests match.
  t = t.replace(/[\s\p{Extended_Pictographic}\uFE0F\u200D]+$/u, '').trim()
  return createHash('sha256').update(t, 'utf8').digest('hex')
}

// The Secure Store list displays a site WITHOUT its scheme (verified live
// 2026-11-30: "https://example.invalid" shows as "example.invalid"), so
// an exact match on the entered URL never lands. Pure + exported for tests.
export function displaySiteFor(site) {
  return String(site || '').replace(/^https?:\/\//i, '').replace(/\/+$/, '')
}

// RC2 scroll fix v2 (2026-11-26): the scroll loop must scroll the TRUE
// scrollable ancestor of the transcript, not [role="log"] itself, and
// atTop must only be claimed when the first DOM message is a user prompt
// whose key stabilised. pickScrollableElement / scrollChainGeometry run
// in page context (evaluate / evaluateHandle callbacks) so they reference
// only document/window and their own locals — never module scope.
export function isAtThreadTop(firstRole, firstKeyStable, stabilised) { return stabilised === true && firstKeyStable === true && firstRole === 'user'; }

function pickScrollableElement() {
  const item = document.querySelector('[data-message-item]');
  const start = document.querySelector('[role="log"]') || (item && item.parentElement) || document.body;
  let el = start;
  for (let i = 0; i < 6 && el; i++) {
    if (typeof el.scrollHeight === 'number' && typeof el.clientHeight === 'number' && el.scrollHeight > el.clientHeight + 4) return el;
    el = el.parentElement;
  }
  return document.scrollingElement || document.documentElement;
}

function scrollChainGeometry() {
  const item = document.querySelector('[data-message-item]');
  const start = document.querySelector('[role="log"]') || (item && item.parentElement) || document.body;
  const walked = [];
  let el = start;
  for (let i = 0; i < 6 && el; i++) {
    walked.push(el);
    el = el.parentElement;
  }
  const rows = walked.map((el) => ({
    tag: el.tagName,
    cls: typeof el.className === 'string' ? el.className.slice(0, 120) : '',
    role: (typeof el.getAttribute === 'function' ? el.getAttribute('role') : null) || '',
    scrollHeight: el.scrollHeight,
    clientHeight: el.clientHeight,
    scrollTop: el.scrollTop,
    scrollable: el.scrollHeight > el.clientHeight + 4
  }));
  const scrollingElement = document.scrollingElement;
  if (scrollingElement && walked.indexOf(scrollingElement) === -1) {
    rows.push({
      tag: scrollingElement.tagName,
      cls: typeof scrollingElement.className === 'string' ? scrollingElement.className.slice(0, 120) : '',
      role: (typeof scrollingElement.getAttribute === 'function' ? scrollingElement.getAttribute('role') : null) || '',
      scrollHeight: scrollingElement.scrollHeight,
      clientHeight: scrollingElement.clientHeight,
      scrollTop: scrollingElement.scrollTop,
      scrollable: scrollingElement.scrollHeight > scrollingElement.clientHeight + 4
    });
  }
  return rows;
}

// RC2 scroll fix v4 (2026-11-26): column-reverse feeds sweep negative targets toward -maxTop;
// non-reversed feeds keep the positive sweep toward +maxTop. scrollSign records the regime.
// feedFlexDirection / feedTopSnippet run in page context (evaluate callbacks) so they reference
// only document/window and their own locals — never module scope.

function feedFlexDirection() {
  const item = document.querySelector('[data-message-item]');
  const start = document.querySelector('[role="log"]') || (item && item.parentElement) || document.body;
  let el = start;
  const rows = [];
  for (let i = 0; i < 6 && el; i++) {
    let flexDirection = '';
    if (typeof window.getComputedStyle === 'function') {
      try {
        const style = window.getComputedStyle(el);
        flexDirection = style.flexDirection || '';
      } catch (e) {
        flexDirection = '';
      }
    }
    rows.push({
      tag: el.tagName,
      cls: typeof el.className === 'string' ? el.className.slice(0, 60) : '',
      flexDirection
    });
    el = el.parentElement;
  }
  return rows;
}

function feedTopSnippet() {
  try {
    const item = document.querySelector('[data-message-item]');
    const start = document.querySelector('[role="log"]') || (item && item.parentElement) || document.body;
    let scroller = null;
    let el = start;
    for (let i = 0; i < 6 && el; i++) {
      if (typeof el.scrollHeight === 'number' && typeof el.clientHeight === 'number' && el.scrollHeight > el.clientHeight + 4) {
        scroller = el;
        break;
      }
      el = el.parentElement;
    }
    if (!scroller) {
      scroller = document.querySelector('[role="log"]');
    }
    if (!scroller) {
      return { snippet: '', loadMore: null };
    }
    let snippet = (scroller.innerHTML || '').slice(0, 500);
    if (!snippet) {
      const firstItem = document.querySelector('[data-message-item]');
      if (firstItem) {
        snippet = (firstItem.outerHTML || '').slice(0, 500);
      }
    }
    if (!snippet) {
      snippet = '';
    }
    let loadMore = null;
    if (typeof scroller.querySelectorAll === 'function') {
      const buttons = scroller.querySelectorAll('button');
      for (const btn of buttons) {
        const text = (btn.innerText || '').trim();
        if (/load more|show more|older/i.test(text)) {
          loadMore = text.slice(0, 80);
          break;
        }
      }
    }
    return { snippet, loadMore };
  } catch (e) {
    return { snippet: '', loadMore: null };
  }
}

// Pure attribution for _readDelta (exported for testing): given all
// messages in DOM order ({role, text}), the assistant-message count at
// the last read, and the set of digests of prompts sent through the shim,
// return the new assistant messages and each one's origin.
//   'shim'    - the preceding user message was sent through the shim
//               (daemon, subagent, or any other shim caller): mirror it.
//   'browser' - the preceding user message was typed in the browser by
//               the owner: do NOT mirror it, they are already looking at it.
// A message with no preceding user message defaults to 'shim' (mirror),
// preserving the old behaviour for greetings/continuations.
export function attributeDelta(all, since, sentDigests) {
  const messages = []
  const origins = []
  let assistantIndex = 0
  let lastUserDigest = null
  for (const m of all || []) {
    if (m.role === 'user') {
      lastUserDigest = m.text ? promptDigest(m.text) : null
    } else if (m.role === 'assistant') {
      if (assistantIndex >= since && m.text) {
        messages.push(m.text)
        origins.push(lastUserDigest !== null && !sentDigests.has(lastUserDigest) ? 'browser' : 'shim')
      }
      assistantIndex++
    }
  }
  return { messages, origins }
}

/** A crashed renderer ("Target crashed") is as dead as a closed target:
 *  page.isClosed() stays false, so without this the driver serves the
 *  dead page forever and every read 500s until a human restarts the
 *  shim (2026-12-16 idle-close wedge). */
export function isTargetDeadError(e) {
  return /Target crashed|Target page, context or browser has been closed/i.test(e?.message || String(e || ''))
}

/** Browser-watch activity lines (round 9): scraped tool/activity card
 *  text is untrusted surface area — it can carry URLs, file paths, and
 *  other-chat titles. Strip those, cap length/count, drop empties and
 *  duplicates. Never invent activity: selector miss returns []. */
export function sanitizeActivity(lines) {
  const out = []
  for (const raw of lines || []) {
    let s = String(raw || '').split('\n')[0].trim()
    s = s.replace(/https?:\/\/\S+/gi, '').replace(/(?:^|\s)(?:\/[\w.-]+){2,}\/?/g, ' ')
      .replace(/\s+/g, ' ').trim().slice(0, 120)
    if (s && !out.includes(s)) out.push(s)
    if (out.length >= 3) break
  }
  return out
}


// Turn scheduler (2026-12-22 concurrency fix, Apinex consensus 3/4:
// serial turn lock; Kimi parallel-contexts dissent rejected — auth/
// session/memory per context unproven). One page per bot means ONE
// turn at a time across ALL entry points. Daemon split send/wait
// bursts used to free the serial queue between bursts, letting
// tg-chat navigations and second sends move the page mid-turn and
// overwrite _pending. Now: a turn (atomic chat, or send..wait) holds
// the turn slot until it completes; wait bursts for the active turn
// jump ahead of queued ops; other ops (reads that navigate, secure
// store, media) queue behind the turn. Exempt ops (approval decide)
// may interleave because they act on the active turn's own card.
export class TurnScheduler {
  constructor() { this.queue = []; this.running = false; this.activeTurn = false; this.depth = 0 }
  submit(fn, kind = 'op') {
    this.depth++
    return new Promise((resolve, reject) => {
      this.queue.push({ fn, kind, resolve, reject })
      this._pump()
    }).finally(() => { this.depth-- })
  }
  _eligible(e) {
    if (!this.activeTurn) return true
    return e.kind === 'turn-wait' || e.kind === 'exempt'
  }
  _pump() {
    if (this.running) return
    const i = this.queue.findIndex((e) => this._eligible(e))
    if (i < 0) return
    const [e] = this.queue.splice(i, 1)
    this.running = true
    if (e.kind === 'turn-start' || e.kind === 'turn-atomic') this.activeTurn = true
    Promise.resolve().then(e.fn).then(
      (v) => {
        if (e.kind === 'turn-atomic') this.activeTurn = false
        if (e.kind === 'turn-wait' && !(v && v.timedOut)) this.activeTurn = false
        if (e.kind === 'turn-start' && v && v.sent === false) this.activeTurn = false
        e.resolve(v)
      },
      (err) => {
        // A failed start/wait must not wedge the bot forever.
        if (e.kind !== 'op' && e.kind !== 'exempt') this.activeTurn = false
        e.reject(err)
      },
    ).finally(() => { this.running = false; this._pump() })
  }
}

class MuseDriver {
  constructor() {
    this.ctx = null
    this.page = null
    this.browser = null
    this.lastError = null
    this._scheduler = new TurnScheduler()
    this._readQueue = Promise.resolve()
    this._serialDepth = 0 // queued + running _serial ops (prefetch idle gate)
    this._readDepth = 0
    this._pending = null // {before, t0} of the most recent send(), consumed by waitForReply()
    this._lastDeltaCount = 0 // assistant-message count at the last read; readDelta() returns what came after
    this._pageCrashed = false // set by the page 'crash' event; a crashed target is not closed, so isRunning must check it
    this._navLock = 0 // >0 while a send is between open and submit; reload/recover navigation is forbidden
    this._opLabel = 'idle' // current browser op, stamped on framenavigated logs to identify navigation movers
    this._attachmentCache = new Map() // url -> {mime,b64,bytes,ts}; blob: URLs die on navigation, bytes cached at scrape time survive
    this._sentPromptDigests = new Set() // sha256 digests of prompts sent via _send (shim-origin); a user message whose digest is NOT here was typed in the browser
  }

  /** Serialize browser actions (one window = one action at a time). */
  _serial(fn, kind = 'op') {
    this._serialDepth++
    return this._scheduler.submit(fn, kind).finally(() => { this._serialDepth-- })
  }

  /** True only when no serial browser op is queued or running.
   *  Prefetch must never contend with a user turn/read. */
  isIdle() { return this._serialDepth === 0 }

  /** Read-only probes get their own queue. A long turn holds _serial for up
   *  to 240 s (and a re-poll gives a fresh 240 s window), so reads and
   *  approvals queued behind it time out at the daemon's 30 s limit -- and
   *  a turn waiting on an approval deadlocks until the deadline, because
   *  the approval call itself is queued behind the turn. Reads only scrape
   *  the DOM; they never type or click, so running them beside a turn is
   *  safe. This is the /muse/read + /muse/approval hang (health stays
   *  green because status() never touches _serial). */
  _readSerial(fn) {
    this._readDepth++
    const run = this._readQueue.then(fn, fn)
    this._readQueue = run.then(() => {}, () => {})
    return run.finally(() => { this._readDepth-- })
  }

  isRunning() {
    return !!(this.ctx && this.page && !this._pageCrashed && !this.page.isClosed())
  }

  async launch() {
    if (this.isRunning()) return this.page
    if (this._launching) return this._launching
    this._launching = this._launchOnce().finally(() => { this._launching = null })
    return this._launching
  }

  async _launchOnce() {
    if (this.isRunning()) return this.page
    const { chromium } = await import('playwright-core')

    const launchPersistent = () =>
      chromium.launchPersistentContext(PROFILE_DIR, {
        ...(EXECUTABLE_PATH ? { executablePath: EXECUTABLE_PATH } : { channel: CHANNEL }),
        headless: HEADLESS,
        viewport: { width: 1366, height: 900 },
        acceptDownloads: false,
        ignoreDefaultArgs: ['--enable-automation'],
        args: [
          '--no-sandbox',
          '--no-first-run',
          '--no-default-browser-check',
          '--disable-blink-features=AutomationControlled',
          '--disable-features=Translate,OptimizationGuideModelDownloading',
        ],
      })
    const attachCDP = async (url) => {
      this.browser = await chromium.connectOverCDP(url)
      this.ctx = this.browser.contexts()[0] || (await this.browser.newContext())
    }

    if (process.env.MUSE_CDP) {
      // Escape hatch: attach to a Chrome you already started with
      //   chrome.exe --remote-debugging-port=9222
      // Reuses all your existing logins; the driver will not own the browser.
      try {
        await attachCDP(process.env.MUSE_CDP)
      } catch (e) {
        this.browser = null
        this.ctx = null
        this.ctx = await launchPersistent()
      }
    } else {
      try {
        this.ctx = await launchPersistent()
      } catch (e) {
        // The profile is probably locked by an already-running Chrome (e.g. one
        // started with --remote-debugging-port=9222). Attach to it instead of
        // failing; only if nothing is listening on the CDP port do we rethrow.
        const msg = String((e && e.message) || e)
        if (!/singleton|lock|profile|already running|browser is already/i.test(msg)) throw e
        try {
          await attachCDP('http://127.0.0.1:9222')
        } catch {
          throw new Error(
            `Could not open the Muse Chrome profile (${PROFILE_DIR}): it is locked by ` +
              `another Chrome window, and no debugger is listening on 127.0.0.1:9222. ` +
              `Close the Chrome window using this profile, or restart it with ` +
              `--remote-debugging-port=9222 and set MUSE_CDP=http://127.0.0.1:9222.`,
          )
        }
      }
    }

    this.ctx.on('close', () => {
      this.ctx = null
      this.page = null
      this.browser = null
    })
    const pages = this.ctx.pages()
    this.page = pages.find((p) => p.url().includes('muse.ai')) || pages[0] || (await this.ctx.newPage())
    this._pageCrashed = false
    this.page.on('crash', () => { this._pageCrashed = true })
    this._instrumentNavigation(this.page)
    this.page.setDefaultTimeout(LAUNCH_TIMEOUT)
    await this.gotoApp()
    return this.page
  }

  /** Log every main-frame navigation with the op that owned the page.
   *  Live 2026-12-22: targeted sends moved thread->main ~18s in with no
   *  log line naming the mover. framenavigated + op label + navLock
   *  distinguishes SPA redirect (op=send, no driver nav call) from a
   *  driver goto/reload (op label changes) and read-queue interference. */
  _instrumentNavigation(page) {
    if (!page || page.__navInstrumented) return
    page.__navInstrumented = true
    page.on('framenavigated', (frame) => {
      try {
        if (frame !== page.mainFrame()) return
        console.log(`[muse-driver] nav url=${frame.url()} op=${this._opLabel} navLock=${this._navLock} ts=${Date.now()}`)
      } catch {}
    })
  }

  async gotoApp() {
    const p = await this.requirePage()
    if (!p.url().startsWith(APP_ORIGIN)) {
      await p.goto(APP_URL, { waitUntil: 'domcontentloaded', timeout: LAUNCH_TIMEOUT })
    }
    return p
  }

  async requirePage() {
    if (this._pageCrashed) {
      // Renderer crashed (often right after an idle-close re-warm):
      // recycle the whole browser against the same persistent profile
      // instead of handing back the dead page. Session survives in
      // the profile; no re-auth.
      await this.close().catch(() => {})
      this._pageCrashed = false
    }
    if (!this.isRunning()) await this.launch()
    return this.page
  }

  /** Mark the current page dead after a Target-crashed/closed error so
   *  the next requirePage() relaunches instead of reusing it. */
  _markTargetDead(e) {
    if (isTargetDeadError(e)) this._pageCrashed = true
    return this._pageCrashed
  }

  /** Cookie-based auth probe performed from inside the page origin. */
  async checkAuth() {
    const p = await this.requirePage()
    try {
      const r = await p.evaluate(async () => {
        try {
          const res = await fetch('/api/auth/check', {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: '{}',
            credentials: 'same-origin',
          })
          const j = await res.json().catch(() => null)
          return { status: res.status, ok: !!(j && j.ok), viewerId: (j && j.viewer_id) || null }
        } catch (e) {
          return { status: 0, ok: false, error: String(e) }
        }
      })
      // 2026-12-15: a single definitive not-ok probe during a cold /
      // contended page load reported "not logged in" for a session that
      // was in fact valid (loggedIn:true minutes later, no re-login).
      // Re-probe once after a short settle before declaring logout.
      if (r && r.status !== 0 && !r.ok) {
        await sleep(3000)
        const r2 = await p.evaluate(async () => {
          try {
            const res = await fetch('/api/auth/check', {
              method: 'POST',
              headers: { 'content-type': 'application/json' },
              body: '{}',
              credentials: 'same-origin',
            })
            const j = await res.json().catch(() => null)
            return { status: res.status, ok: !!(j && j.ok), viewerId: (j && j.viewer_id) || null }
          } catch (e) {
            return { status: 0, ok: false, error: String(e) }
          }
        }).catch(() => null)
        if (r2 && (r2.ok || r2.status === 0)) return r2
      }
      return r
    } catch (e) {
      return { status: 0, ok: false, error: String(e) }
    }
  }

  async hasComposer(timeoutMs = 8000) {
    const p = await this.requirePage()
    try {
      await p.locator(SELECTORS.editor).first().waitFor({ state: 'visible', timeout: timeoutMs })
      return true
    } catch {
      return false
    }
  }

  async status() {
    const running = this.isRunning()
    const url = running ? this.page.url() : null
    const shimAgeS = Math.round(process.uptime())
    if (!running) {
      return { browserRunning: false, url: null, loggedIn: false, composerReady: false, authState: 'browser_down', sidebarReady: false, shimAgeS, profileDir: PROFILE_DIR, headless: HEADLESS, queueDepth: this._serialDepth, readQueueDepth: this._readDepth, idle: this.isIdle() }
    }
    const auth = await this.checkAuth()
    let composerReady = await this.hasComposer(2500)
    // Transient DOM miss: during navigation/re-render the editor is
    // briefly not visible, which used to flag a healthy bot
    // composer_not_ready for one watchdog cycle (99 of 101 unhealthy
    // bot-cycles in 24h were single-cycle self-recoveries). One retry
    // before declaring not-ready, ONLY when auth already proved ok so
    // a real logout is never delayed or masked.
    if (!composerReady && auth.ok) composerReady = await this.hasComposer(1500)
    // Auth vs DOM: a sidebar/composer miss is NEVER a logout verdict.
    // authState distinguishes a real auth failure (auth endpoint says
    // not-ok) from a DOM that has not rendered and from a probe error
    // (endpoint unreachable / renderer wedged), so callers escalate a
    // real logout only on auth_failed after a relaunch (see recover()).
    let authState
    if (auth.ok) authState = composerReady ? 'ok' : 'dom_not_ready'
    else if (auth.status === 0 || auth.error) authState = 'probe_error'
    else authState = 'auth_failed'
    let sidebarReady = false
    try {
      sidebarReady = (await this.page.locator(SELECTORS.editor).count()) > 0
    } catch { sidebarReady = false }
    return {
      browserRunning: true,
      url,
      loggedIn: auth.ok,
      viewerId: auth.viewerId || null,
      composerReady,
      authState,
      sidebarReady,
      queueDepth: this._serialDepth,
      readQueueDepth: this._readDepth,
      idle: this.isIdle(),
      shimAgeS,
      profileDir: PROFILE_DIR,
      headless: HEADLESS,
    }
  }

  /** Recover a wedged tab/renderer without losing the profile/session.
   *  Step 1: reload the page. Step 2 (only if still bad and this driver
   *  owns the browser, never a CDP-attached user browser): close and
   *  relaunch against the same persistent profile. Escalate a real
   *  logout only when the auth check still fails after relaunch. */
  async recover() {
    // Never reload/relaunch mid-send: reload of /thread/<uuid>
    // redirects to main and would move a targeted turn ambient
    // (live 2026-12-22). The send's own verify-retry owns recovery.
    if (this._navLock > 0) {
      const st = await this.status().catch(() => ({}))
      return { ...st, recovered: false, action: 'deferred_send_in_progress', escalate: false }
    }
    const before = await this.status().catch(() => null)
    if (before && before.loggedIn && before.composerReady) {
      return { ...before, recovered: true, action: 'none', escalate: false }
    }
    try {
      if (this.page) await this.page.reload({ waitUntil: 'domcontentloaded', timeout: 30000 })
    } catch {}
    let st = await this.status().catch(() => null)
    if (st && st.loggedIn && st.composerReady) {
      return { ...st, recovered: true, action: 'reload', escalate: false }
    }
    if (!this.browser) {
      // Own browser: clean tab/browser recycle, profile preserved.
      // Sent-prompt digests survive close() by design (idle-close rule).
      await this.close().catch(() => {})
      await this.gotoApp().catch(() => {})
      st = await this.status().catch(() => null)
      if (st && st.loggedIn && st.composerReady) {
        return { ...st, recovered: true, action: 'relaunch', escalate: false }
      }
    }
    st = st || (await this.status().catch(() => ({})))
    return {
      ...st,
      recovered: false,
      action: this.browser ? 'reload_only_cdp_attached' : 'relaunch_failed',
      escalate: st.authState === 'auth_failed',
    }
  }

  /** Open the app and, if needed, wait for the user to complete Meta login. */
  async login(timeoutMs = 300000) {
    await this.gotoApp()
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      const auth = await this.checkAuth()
      if (auth.ok) return { loggedIn: true, viewerId: auth.viewerId || null }
      await sleep(2000)
    }
    return { loggedIn: false, hint: 'Complete the Meta sign-in in the opened Chrome window, then call muse_login again or muse_status.' }
  }

  async _newChat() {
    const p = await this.requirePage()
    await this.gotoApp()
    // Count rendered user+assistant messages in the current thread.
    // Returns -1 if the transcript cannot be read (treated as unknown,
    // never as "empty" — an unreadable transcript must not pass as a
    // fresh thread).
    const countMessages = async () => {
      try {
        const a = await p.locator(SELECTORS.assistant).count()
        const u = await p.locator(SELECTORS.user).count()
        return a + u
      } catch { return -1 }
    }
    // Baseline: wait until the current transcript count is stable for
    // two consecutive polls, so a half-rendered old thread cannot read
    // as empty (same burst-render hazard _send already guards against).
    let beforeCount = await countMessages()
    let stablePolls = 0
    for (let i = 0; i < 10 && stablePolls < 2; i++) {
      await sleep(500)
      const n = await countMessages()
      if (n === beforeCount) stablePolls++
      else { beforeCount = n; stablePolls = 0 }
    }
    const beforeUrl = p.url()
    // The app's own "New side chat" control is the ONLY way to open a
    // fresh thread. If it is missing, or the thread does not change
    // after clicking it, FAIL LOUDLY. There is deliberately NO fallback
    // to the home composer: the old fallback silently sent the prompt
    // into the current (main) chat and returned ok:true — 2026-11-17,
    // /new "worked" but every reply still landed in chat 2.
    const btn = p.getByRole('button', { name: /new side chat/i })
    await btn.first().waitFor({ state: 'attached', timeout: 10000 }).catch(() => {})
    if (!(await btn.count())) {
      throw new Error('cannot start a new Muse chat: "New side chat" button not found — refusing to fall back to the current chat')
    }
    await btn.first().click({ timeout: 5000 })
    await this.waitForComposer()
    // Verify the thread actually changed: either the URL changed, or
    // the transcript is now empty. Poll briefly — the app may navigate
    // async after the click. If we are still on the old populated
    // thread, throw instead of sending into it. (If the previous thread
    // was already empty, sending there IS a fresh thread, so count 0
    // passes even with an unchanged URL.)
    let afterUrl = p.url()
    let afterCount = await countMessages()
    for (let i = 0; i < 10 && afterUrl === beforeUrl && afterCount !== 0; i++) {
      await sleep(500)
      afterUrl = p.url()
      afterCount = await countMessages()
    }
    const changed = afterUrl !== beforeUrl || afterCount === 0
    if (!changed) {
      throw new Error(`new Muse chat did not open: still on ${beforeUrl} with ${afterCount} messages — refusing to send into the current chat`)
    }
    // New thread: the delta baseline and the shim-sent prompt digests
    // belong to the old thread. Reset both so the next readDelta starts
    // from this thread's transcript instead of silently skipping it.
    this._lastDeltaCount = await p.locator(SELECTORS.assistant).count().catch(() => 0)
    this._sentPromptDigests.clear()
    return { ok: true, url: afterUrl, beforeUrl, messagesBefore: beforeCount, messagesAfter: afterCount }
  }

  async newChat() {
    return this._serial(() => this._newChat())
  }

  /**
   * Normalize attachment entries into Playwright file payloads.
   * Accepts: "C:\\path\\img.png" | { path } | { url } (http/https/data:) |
   *          { name, mimeType, buffer } (Buffer or base64 string).
   */
  async _toFilePayloads(files) {
    const out = []
    for (const f of files || []) {
      if (!f) continue
      let e = f
      if (typeof e === 'string') e = /^(https?:|data:)/i.test(e) ? { url: e } : { path: e }

      if (e.buffer) {
        const buf = Buffer.isBuffer(e.buffer) ? e.buffer : Buffer.from(e.buffer, 'base64')
        out.push({ name: e.name || 'file', mimeType: e.mimeType || 'application/octet-stream', buffer: buf })
        continue
      }
      if (e.url && /^data:/i.test(e.url)) {
        const m = e.url.match(/^data:([^;,]*)(;base64)?,(.*)$/s)
        if (m) {
          const buf = Buffer.from(m[3], m[2] ? 'base64' : 'utf8')
          out.push({ name: e.name || `attachment`, mimeType: m[1] || e.mimeType || 'application/octet-stream', buffer: buf })
          continue
        }
      }
      if (e.url && /^file:\/\//i.test(e.url)) { out.push(fileURLToPath(e.url)); continue }
      if (e.url && /^https?:\/\//i.test(e.url)) {
        // Bound the fetch: a hung attachment URL otherwise blocks the
        // serial queue (and therefore every write) indefinitely.
        const res = await fetch(e.url, { signal: AbortSignal.timeout(60000) })
        if (!res.ok) throw new Error(`failed to fetch attachment ${e.url}: ${res.status}`)
        const buf = Buffer.from(await res.arrayBuffer())
        let name = e.name
        if (!name) { try { name = decodeURIComponent(new URL(e.url).pathname.split('/').pop()) || 'attachment' } catch { name = 'attachment' } }
        out.push({ name, mimeType: res.headers.get('content-type') || e.mimeType || 'application/octet-stream', buffer: buf })
        continue
      }
      if (e.url) { out.push(e.url); continue } // bare local path passed via `url`
      if (e.path) out.push(e.path)
    }
    return out
  }

  /** Attach files/images/videos to the composer (no send). */
  async attachFiles(files) {
    return this._serial(() => this._attachFiles(files))
  }

  async _attachFiles(files) {
    const payloads = await this._toFilePayloads(files)
    if (!payloads.length) return { ok: true, count: 0 }
    const p = await this.requirePage()
    await this.gotoApp()
    await this.waitForComposer()
    await p.locator(SELECTORS.fileInput).first().setInputFiles(payloads)
    await sleep(600) // let the app register the attachment(s)
    return { ok: true, count: payloads.length }
  }

  async waitForComposer(timeoutMs = 90000, { allowReload = true } = {}) {
    // Reloading /thread/<uuid> redirects to main: under a targeted
    // send (nav lock) reload is forbidden, stuck states throw so the
    // send retry loop can re-open the target instead.
    if (this._navLock > 0) allowReload = false
    const p = await this.requirePage()
    try {
      await p.locator(SELECTORS.editor).first().waitFor({ state: 'visible', timeout: timeoutMs })
    } catch (e) {
      // 2026-12-08 (Dex outage): the tab can wedge on a half-loaded page
      // (spinning renderer, stalled load) so the composer never appears and
      // every send then fails the same way until a manual service restart.
      // Reload once and retry once so a wedged tab heals itself.
      if (!allowReload) throw e
      try { await p.reload({ waitUntil: 'domcontentloaded', timeout: 30000 }) } catch {}
      await p.locator(SELECTORS.editor).first().waitFor({ state: 'visible', timeout: timeoutMs })
    }
    // wait until not busy (aria-busy on composer root)
    let root = p.locator(SELECTORS.composerRoot).first()
    let stuckBusy = false
    try {
      await root.waitFor({ state: 'visible', timeout: 10000 })
      const start = Date.now()
      let busy = null
      while (Date.now() - start < 15000) {
        busy = await root.getAttribute('aria-busy')
        if (busy !== 'true') break
        await sleep(250)
      }
      // 2026-12-09 (Dex outage): a visible composer can still be wedged with
      // aria-busy stuck at 'true', so reload once and re-check visibility and
      // busy state instead of proceeding into guaranteed timeouts.
      stuckBusy = (busy === 'true')
    } catch {
      /* composer root optional */
    }
    if (stuckBusy) {
      console.log(`[muse-driver] composer aria-busy stuck url=${p.url()} op=${this._opLabel} navLock=${this._navLock}`)
      if (!allowReload) throw new Error('composer aria-busy stuck at true — refusing reload under targeted send (reload would redirect to main)')
      try { await p.reload({ waitUntil: 'domcontentloaded', timeout: 30000 }) } catch {}
      // intentional: like the Dec 8 path above, a failed re-wait propagates
      await p.locator(SELECTORS.editor).first().waitFor({ state: 'visible', timeout: timeoutMs })
      root = p.locator(SELECTORS.composerRoot).first()
      let busyAfterReload = null
      try {
        await root.waitFor({ state: 'visible', timeout: 10000 })
        const start2 = Date.now()
        while (Date.now() - start2 < 15000) {
          busyAfterReload = await root.getAttribute('aria-busy')
          if (busyAfterReload !== 'true') break
          await sleep(250)
        }
      } catch {
        /* composer root optional */
      }
      // r4: without this the function returns success into a still-wedged
      // composer and the send types into a dead editor. The throw sits
      // OUTSIDE the try above on purpose: the catch swallows composer
      // errors, so a throw inside it would never escape.
      if (busyAfterReload === 'true') throw new Error('composer still busy (aria-busy stuck at true) after reload — refusing to send into a wedged composer')
    }
  }

  async composerText() {
    const p = await this.requirePage()
    try {
      const el = p.locator(SELECTORS.editor).first()
      const tag = await el.evaluate((e) => e.tagName)
      if (tag === 'TEXTAREA' || tag === 'INPUT') return await el.inputValue()
      return await el.innerText()
    } catch {
      return ''
    }
  }

  /**
   * Send a prompt and wait for the assistant reply to finish streaming.
   * This is send() + waitForReply() in one call; see those for the split.
   * @returns {Promise<{reply:string, messages:string[], threadUrl:string, elapsedMs:number, error?:string, timedOut?:boolean, needsApproval?:boolean}>}
   */
  async _run(prompt, { timeoutMs = 240000, newThread = false, onDelta, files, chat } = {}) {
    const sent = await this._send(prompt, { newThread, files, chat })
    // r4: _send returning sent:false means the prompt never left the
    // composer — waiting ~60 s for a reply that was never sent wastes a
    // turn. Fail fast, but only when the composer still holds the text
    // (proof it never went out); an empty composer means the send
    // probably landed and the confirmation window just missed it.
    if (!sent.sent) {
      const leftover = (await this.composerText().catch(() => '')).trim()
      if (leftover) throw new Error('prompt did not leave the composer — refusing to wait for a reply that was never sent')
    }
    return this._waitForReply({ timeoutMs, onDelta, before: sent.before, t0: sent.t0 })
  }

  /**
   * Send a prompt WITHOUT waiting for the reply (the "send" half of _run).
   * Returns immediately once the message has left the composer. Use
   * waitForReply() to wait for the answer, or getApproval() to check
   * whether Muse is asking for permission mid-reply.
   * @returns {Promise<{sent:boolean, before:number, t0:number, threadUrl:string}>}
   */
  async _send(prompt, { newThread = false, files, chat } = {}) {
    this._opLabel = 'send'
    ;({ chat, newThread } = normalizeChatTarget(chat, newThread))
    const hasFiles = Array.isArray(files) && files.length > 0
    if ((!prompt || !prompt.trim()) && !hasFiles) throw new Error('prompt is empty')
    let p = null
    let before = 0
    let userBefore = 0
    let t0 = Date.now()
    let hadContent = false
    const wantUuid = newThread ? null : targetThreadUuid(chat)
    // Navigation lock open->submit: no reload/recover may move the
    // page while a targeted send is baselining/typing (live
    // 2026-12-22 stuck-busy reload redirected to main). If the page
    // still moves (SPA redirect), verify-retry re-opens the target,
    // re-baselines and retypes — Enter only on the verified thread.
    this._navLock++
    try {
      const prepare = async (attempt) => {
        if (attempt > 1) console.log(`[muse-driver] send retry attempt=${attempt} target=${chat} landed=${p ? p.url() : '(none)'}`)
        p = await this.requirePage()
        if (newThread) await this._newChat()
        else if (chat !== undefined && chat !== null && chat !== '') await this._openChat(chat)
        else await this.gotoApp()
        // Isolation guard: a UUID-targeted turn must be on that exact
        // thread before anything is typed. _openChat already asserts, but
        // a late SPA redirect can still move the page afterwards — retry
        // the open once, then fail loud instead of submitting ambient.
        if (wantUuid && threadUuidFromUrl(p.url()) !== wantUuid) {
          await this._openChat(chat)
          await ensureLandedThread({
            targetUuid: wantUuid, getUrl: () => p.url(), attempts: 1, waitMs: 2000,
          })
        }
        console.log(`[muse-driver] send landed=${p.url()} target=${chat !== undefined ? chat : 'current'} newThread=${newThread}`)
        if (wantUuid) {
          // Fast targeted path (Apinex consensus 2026-12-22, all four
          // models): collapse the open->submit window. _openChat already
          // proved composer-ready on this exact thread; a second
          // waitForComposer pays the 15s aria-busy loop and the auth
          // probe adds seconds more — that ~18s window is exactly when
          // the page moves thread->main. Editor-visible only, then type.
          await p.locator(SELECTORS.editor).first()
            .waitFor({ state: 'visible', timeout: 5000 })
          if (threadUuidFromUrl(p.url()) !== wantUuid) {
            throw new Error(`chat switch landed on wrong thread before typing: target ${wantUuid}, landed ${p.url()} — refusing to submit ambient`)
          }
        } else try {
          await this.waitForComposer()
        } catch (e) {
          // 2026-12-08 (Dex outage): a logged-out session never renders a
          // composer, so without this the failure always presents as a bare
          // 90 s timeout and the real cause stays hidden. Probe auth and say
          // so plainly when the session is definitively logged out.
          const auth = await this.checkAuth().catch(() => null)
          if (auth && auth.status !== 0 && !auth.ok) {
            throw new Error('Muse session is not logged in (auth check failed) - re-authentication needed before turns can run')
          }
          throw e
        }

        // Cold-start readiness gate (2026-11-30): a visible composer is not
        // (skipped on the targeted fast path: _openChat's composer-ready
        // proof on the verified thread is the session evidence, and the
        // auth probe's evaluate+reprobe sleep widens the move window)
        // proof of a live session — on an expired login the page shows a
        // login wall instead. Refuse to type into a logged-out page: a
        // definitive auth failure here is a re-auth job for the owner, not
        // something a retry will fix. A probe that itself errors (status 0)
        // is treated as unknown, not as logged-out.
        if (!wantUuid) {
          const auth = await this.checkAuth().catch(() => null)
          if (auth && auth.status !== 0 && !auth.ok) {
            throw new Error('Muse session is not logged in (auth check failed) — re-authentication needed before turns can run')
          }
        }

        // Clear any transient error notice.
        this.lastError = null

        // Attach images/videos/files (if any) before typing the prompt.
        if (hasFiles) {
          const payloads = await this._toFilePayloads(files)
          if (payloads.length) {
            await p.locator(SELECTORS.fileInput).first().setInputFiles(payloads)
            await sleep(800) // let the app ingest + preview the attachment(s)
          }
        }

        // Baseline: how many user/assistant messages exist BEFORE this prompt.
        // On a cold browser the transcript may still be rendering when the
        // composer appears, so a count taken too early undercounts — and the
        // old messages that render afterwards then look like a fresh reply
        // (seen live 2026-11-16: a warm-up completion returned a stale
        // scheduled-task card instead of the reply). Wait until BOTH counts
        // are stable for two consecutive polls (1 s of quiet) before taking
        // the baseline; a single stable read is not enough — the transcript
        // can render in bursts with >500 ms gaps between batches.
        const countBoth = async () => ({
          a: await p.locator(SELECTORS.assistant).count(),
          u: await p.locator(SELECTORS.user).count(),
        })
        // Single count scan even on targeted path: _lastDeltaCount can
        // be 0 on a virtualised transcript and the wait then returns
        // the PREVIOUS reply as fresh (live drill 2026-12-22).
        ;({ a: before, u: userBefore } = await countBoth())
        const baselineLastText = this._baselineLastText = await p.locator(SELECTORS.assistant).last()
          .evaluate((el) => (el.innerText || '').replace(/^(Assistant message:)\s*/i, '').trim()).catch(() => '')
        let stablePolls = 0
        // Targeted path: _openChat already settled on this thread, one
        // count is the baseline; stable-polling widens the move window.
        for (let i = 0; !wantUuid && i < 10 && stablePolls < 2; i++) {
          await sleep(500)
          const n = await countBoth()
          if (n.a === before && n.u === userBefore) stablePolls++
          else { before = n.a; userBefore = n.u; stablePolls = 0 }
        }

        // Focus + fill the composer. insertText is O(1) for big prompts;
        // fall back to per-key typing if the editor ignores it.
        const editor = p.locator(SELECTORS.editor).first()
        await editor.click()
        await p.keyboard.press('Control+A').catch(() => {})
        await p.keyboard.press('Delete').catch(() => {})
        try { if (prompt) await p.keyboard.insertText(prompt) } catch { /* fall back below */ }
        if (!wantUuid) {
          await sleep(120)
          if (prompt && !(await this.composerText()).trim()) {
            await p.keyboard.type(prompt, { delay: 1 })
          }
          await sleep(150)
        }

        t0 = Date.now()
        // Did the prompt actually land in the composer? An empty composer
        // after a failed type is NOT a sent message — the old confirmation
        // below treated it as one (long-turn live test 2026-11-20: cold
        // browser + new thread, typing went nowhere, composer stayed empty,
        // _send reported sent=true and the wait then failed the prompt check).
        const hadText = wantUuid ? !!prompt : (await this.composerText()).trim().length > 0
        // A files-only message has no text but IS content: without this the
        // loop below only marks it sent when the stop button is observed, and
        // a fast reply means the send button gets clicked a second time.
        hadContent = hadText || hasFiles
        return { before, userBefore, t0, hadContent, baselineLastText }
      }
      if (wantUuid) {
        await submitOnTargetThread({
          targetUuid: wantUuid,
          getUrl: () => p.url(),
          prepare,
          submit: async () => { await p.keyboard.press('Enter') },
          attempts: 3,
          onRetry: ({ attempt, landed }) => console.log(
            `[muse-driver] send moved off target attempt=${attempt} landed=${landed} — re-opening target, refusing ambient submit`),
        })
      } else {
        await prepare(1)
        await p.keyboard.press('Enter')
      }
    } finally {
      this._navLock--
    }

    // Confirm the message actually left the composer; else click the send action.
    let sent = false
    for (let i = 0; i < 10; i++) {
      await sleep(300)
      const txt = (await this.composerText()).trim()
      const stop = await p.locator(SELECTORS.stopButton).first().isVisible().catch(() => false)
      if ((hadContent && txt.length === 0) || stop) { sent = true; break }
    }
    if (!sent) {
      const slot = p.locator(`${SELECTORS.actionSlot} button`).last()
      if (await slot.count()) { await slot.click({ timeout: 5000 }).catch(() => {}) }
      await p.keyboard.press('Control+Enter').catch(() => {})
      // Re-check: a successful fallback click empties the composer /
      // shows the stop button. Without this the caller retries the send
      // and the prompt goes out twice.
      for (let i = 0; i < 5; i++) {
        await sleep(300)
        const txt = (await this.composerText()).trim()
        const stop = await p.locator(SELECTORS.stopButton).first().isVisible().catch(() => false)
        if ((hadContent && txt.length === 0) || stop) { sent = true; break }
      }
    }

    // Mount the newest messages (including the prompt just sent) so the
    // wait's prompt check reads a settled transcript, not a mid-thread
    // virtualised window.
    await this._scrollToNewest(p)

    this._pending = { before, userBefore, t0, prompt, promptDigest: prompt ? promptDigest(prompt) : null, promptConfirmed: false, promptCheckMisses: 0, targetUuid: wantUuid || null, baselineLastText: this._baselineLastText || '' }
    // Record the prompt so _readDelta can tell a shim-sent prompt from one
    // the owner typed in the browser. Bounded: oldest digests evicted.
    if (prompt) {
      this._sentPromptDigests.add(promptDigest(prompt))
      while (this._sentPromptDigests.size > 500) {
        this._sentPromptDigests.delete(this._sentPromptDigests.values().next().value)
      }
    }
    return { sent, before, userBefore, t0, threadUrl: p.url() }
  }

  /**
   * Assistant messages that reply to the most recent user message:
   * everything after the last user message in DOM order. Old messages
   * that render late land BEFORE that user message, so they can never
   * be mistaken for the reply — unlike a numeric count baseline, which
   * undercounts on a cold browser and then treats the late-rendered old
   * message as fresh (the 2026-11-16 stale scheduled-task card).
   */
  async _replyWindow(p) {
    return p.locator(SELECTORS.message).evaluateAll((els) => {
      let lastUser = -1
      els.forEach((el, i) => { if (el.getAttribute('data-message-role') === 'user') lastUser = i })
      return els
        .slice(lastUser + 1)
        .filter((el) => el.getAttribute('data-message-role') === 'assistant')
        // Same role-prefix strip as _readChat/_readDelta: innerText carries
        // "Assistant message:", and without stripping it the reply relayed
        // to the user is prefixed with the label.
        .map((el) => (el.innerText || '').replace(/^(You:|User message:|Assistant message:)\s*/i, '').trim())
        .filter(Boolean)
    })
  }

  /**
   * Scroll the transcript to its newest end so the latest messages mount.
   * The transcript renders a ~40-message virtualised window, and a cold
   * load can restore it mid-thread: the newest messages (including a
   * just-sent prompt) are not in the DOM until the view is scrolled to
   * the newest end. `scrollTop = scrollHeight` lands on the newest end
   * in both feed regimes (in a column-reverse feed it clamps to 0, which
   * IS the newest end). Never throws: scrolling must not fail a turn.
   */
  async _scrollToNewest(p) {
    try {
      const container = await p.evaluateHandle(pickScrollableElement)
      try {
        await container.evaluate((el) => { el.scrollTop = el.scrollHeight })
        await p.evaluate(() => window.scrollTo(0, document.body.scrollHeight)).catch(() => {})
      } finally {
        await container.dispose().catch(() => {})
      }
    } catch { /* scrolling must never fail a turn */ }
  }

  /**
   * Wait for the assistant reply to finish (the "wait" half of _run).
   * Uses the pending send's before/t0 when available. With no pending
   * send and no explicit baseline there is nothing to wait on — fail
   * closed instead of falling back to the last assistant message, which
   * would return a stale reply as if it were fresh.
   *
   * The reply is tied to the prompt just sent: first the prompt itself
   * must appear as a new user message, then the reply is read as the
   * assistant messages AFTER that user message in DOM order — never
   * "whatever the last assistant message is".
   */
  async _waitForReply({ timeoutMs = 240000, onDelta, before, t0, userBefore } = {}) {
    const p = await this.requirePage()
    // Dead/redirecting thread guard: SPA can move thread->main ~10s
    // after a verified submit (live 2026-12-22, thread 66a0). Reading
    // the reply from main returns another chat's text. Re-open the
    // target; if it will not stay, fail loud as dead-thread so the
    // daemon provisions a fresh dedicated thread — never read ambient.
    const pendingTarget = this._pending && this._pending.targetUuid
    if (pendingTarget && threadUuidFromUrl(p.url()) !== pendingTarget) {
      console.log(`[muse-driver] wait page moved off target landed=${p.url()} target=${pendingTarget} — re-opening`)
      await this._openChat(`${APP_ORIGIN}/thread/${pendingTarget}`).catch(() => {})
      if (threadUuidFromUrl(p.url()) !== pendingTarget) {
        return { reply: '', messages: [], threadUrl: p.url(), elapsedMs: 0,
          error: `dedicated thread dead: target ${pendingTarget} redirects to ${p.url()} — refusing to read ambient` }
      }
    }
    const pending = this._pending || {}
    if (before === undefined && pending.before === undefined) {
      return { reply: '', messages: [], threadUrl: p.url(), elapsedMs: 0, error: 'waitForReply called with no pending send — call muse_send first' }
    }
    const start = before !== undefined ? before : pending.before
    const startUser = userBefore !== undefined ? userBefore : pending.userBefore
    const startTime = t0 !== undefined ? t0 : (pending.t0 !== undefined ? pending.t0 : Date.now())
    // Re-pollable wait (long-turn fix, 2026-11-20): a caller may wait in
    // short bursts (send once, wait many times) for a turn that runs
    // longer than one wait window. The deadline must give a fresh window
    // on a re-poll, not one anchored at the original send time (long past
    // by then). For a fresh call startTime is ~now, so this is identical
    // to before. _pending is cleared only when the turn actually
    // finishes (or the send is proven bad), never on timeout, so a later
    // wait call can resume watching the same turn.
    const deadline = Math.max(startTime + timeoutMs, Date.now() + timeoutMs)
    let started = false
    let lastText = ''
    let committed = ''
    let stableSince = Date.now()
    let timedOut = false

    // The send must have landed: wait for the prompt to render as a new
    // user message. If it never appears, fail closed — do not return
    // whatever old assistant message happens to be last.
    //
    // 2026-11-30 (Quinn, 16:22 UTC): this check failed on a cold browser
    // with a heavy thread (556 messages) even though the prompt HAD
    // landed and Muse answered it — the new user message had not mounted
    // in the virtualised transcript (~40-message window) within the old
    // 20 s window, the daemon sent the fallback, and the real reply was
    // then lost. So the check now (a) scrolls to the newest end so the
    // latest messages mount, (b) also accepts a text match on the prompt
    // itself and a visibly running turn (stop button + empty composer)
    // as proof the prompt was accepted, and (c) does NOT fail on one
    // fruitless poll: it takes up to 3 polls (~60 s) before declaring
    // the send dead, and a running turn is reported as timedOut (not an
    // error) so the caller keeps waiting for the reply that is coming.
    // Once confirmed, promptConfirmed skips the check on re-polls.
    const pendingPrompt = this._pending || {}
    let waitMoves = 0
    const guardTarget = async () => {
      if (!pendingTarget || threadUuidFromUrl(p.url()) === pendingTarget) return true
      waitMoves++
      console.log(`[muse-driver] wait moved off target #${waitMoves} landed=${p.url()} target=${pendingTarget}`)
      if (waitMoves >= 2) return false
      await this._openChat(`${APP_ORIGIN}/thread/${pendingTarget}`).catch(() => {})
      return threadUuidFromUrl(p.url()) === pendingTarget
    }
    const deadResult = () => ({ reply: '', messages: [], threadUrl: p.url(), elapsedMs: Date.now() - startTime,
      error: `dedicated thread dead: target ${pendingTarget} redirects to ${p.url()} — refusing to read ambient` })
    if (startUser !== undefined && !pendingPrompt.promptConfirmed) {
      const userDeadline = Math.min(deadline, Date.now() + 20000)
      let promptSeen = false
      let turnRunning = false
      const sentDigest = pendingPrompt.promptDigest || (pendingPrompt.prompt ? promptDigest(pendingPrompt.prompt) : null)
      while (Date.now() < userDeadline) {
        if (!(await guardTarget())) return deadResult()
        await this._scrollToNewest(p)
        await sleep(300)
        if (startUser > 0 && (await p.locator(SELECTORS.user).count()) > startUser) { promptSeen = true; break }
        if (sentDigest && (await p.locator(SELECTORS.user).count()) > 0) {
          const lastUserText = await p.locator(SELECTORS.user).last().evaluate((el) => (el.innerText || '').replace(/^(You:|User message:)\s*/i, '').trim()).catch(() => '')
          if (lastUserText && promptDigest(lastUserText) === sentDigest) { promptSeen = true; break }
        }
        const stop = await p.locator(SELECTORS.stopButton).first().isVisible().catch(() => false)
        const composerEmpty = (await this.composerText()).trim().length === 0
        if (stop && composerEmpty) { turnRunning = true; break }
      }
      if (promptSeen || turnRunning) {
        if (this._pending) this._pending.promptConfirmed = true
      } else if ((pendingPrompt.promptCheckMisses || 0) >= 2) {
        // Three consecutive polls (~60 s) with no mounted prompt and no
        // running turn: the send genuinely failed — nothing to resume.
        this._pending = null
        return { reply: '', messages: [], threadUrl: p.url(), elapsedMs: Date.now() - startTime, error: 'prompt did not appear in the transcript — refusing to return a stale reply' }
      } else {
        // Not proven dead yet: keep _pending so the next wait() resumes
        // the check, and report timedOut so the caller re-polls instead
        // of failing the turn on one slow render.
        if (this._pending) this._pending.promptCheckMisses = (pendingPrompt.promptCheckMisses || 0) + 1
        return { reply: '', messages: [], threadUrl: p.url(), elapsedMs: Date.now() - startTime, timedOut: true }
      }
      if (turnRunning && !promptSeen) {
        // A turn is running but its prompt has not mounted yet: the
        // reply is coming. Report timedOut (not an error) so the caller
        // keeps polling; _pending is kept so the next wait() resumes it.
        return { reply: '', messages: [], threadUrl: p.url(), elapsedMs: Date.now() - startTime, timedOut: true }
      }
    }

    // Read the reply window: assistant messages after the last user
    // message (positional), or — for callers without a user baseline —
    // the legacy count slice.
    const readWindow = async () => {
      if (startUser !== undefined) return this._replyWindow(p)
      return p.locator(SELECTORS.assistant).evaluateAll(
        (els, s) => els.slice(s).map((e) => (e.innerText || '').replace(/^(You:|User message:|Assistant message:)\s*/i, '').trim()).filter(Boolean),
        start,
      )
    }

    while (Date.now() < deadline) {
      if (!(await guardTarget())) return deadResult()
      // count() returns 1 for a mounted-but-hidden button; isVisible()
      // is the actual "is a turn running" signal.
      const stop = await p.locator(SELECTORS.stopButton).first().isVisible().catch(() => false)
      if (stop) started = true
      const items = await readWindow()
      // Never return the pre-send last reply as fresh (baseline count
      // can be 0 on an unmounted transcript, live drill 2026-12-22).
      const freshItems = pendingPrompt.baselineLastText
        ? items.filter((t) => t !== pendingPrompt.baselineLastText)
        : items
      if (freshItems.length) {
        const txt = freshItems[freshItems.length - 1]
        if (txt !== lastText) {
          lastText = txt
          stableSince = Date.now()
        }
        const idle = Date.now() - stableSince
        // Commit only stable + monotonic growth (never a re-written draft).
        if (onDelta && txt && txt !== committed && txt.startsWith(committed) && idle >= STREAM_QUIET_MS) {
          committed = txt
          try { onDelta(committed) } catch { /* ignore */ }
        }
        if (!stop && ((started && idle > 1200) || (!started && idle > 2500))) break
      }
      if (await p.locator(SELECTORS.errorNotice).count()) {
        this.lastError = await p.locator(SELECTORS.errorNotice).first().innerText().catch(() => 'assistant error')
      }
      await sleep(300)
    }
    if (Date.now() >= deadline) timedOut = true
    // Clear the pending send only when the turn actually finished; on
    // timeout keep it so a later wait() call resumes this turn.
    if (!timedOut) this._pending = null

    const rawItems = await readWindow()
    const items = pendingPrompt.baselineLastText
      ? rawItems.filter((t) => t !== pendingPrompt.baselineLastText) : rawItems
    const reply = (items.length ? items[items.length - 1] : lastText).trim()
    const needsApproval = (await p.locator(SELECTORS.approvalStack).count()) > 0
    const activity = timedOut ? await this._activity(p) : []

    // Flush any remainder that arrived after the last stable commit.
    if (onDelta && reply && reply !== committed && reply.startsWith(committed)) {
      try { onDelta(reply) } catch { /* ignore */ }
    }

    return {
      reply,
      messages: items,
      threadUrl: p.url(),
      elapsedMs: Date.now() - startTime,
      ...(this.lastError ? { error: this.lastError } : {}),
      ...(timedOut ? { timedOut: true } : {}),
      ...(needsApproval ? { needsApproval: true } : {}),
      ...(activity.length ? { activity } : {}),
    }
  }

  /** Activity/tool card titles from the newest assistant message
   *  (browser-watch, round 9). Candidate selectors only; any miss or
   *  error returns [] and the caller degrades to elapsed-only. Runs
   *  inside the serial wait, so no extra page contention. */
  async _activity(p) {
    try {
      const lines = await p.evaluate(() => {
        const items = document.querySelectorAll('[data-message-item][data-message-role="assistant"]')
        const last = items[items.length - 1]
        if (!last) return []
        const sels = '[data-testid*="tool"],[data-testid*="activity"],[data-testid*="browser"],[data-activity]'
        return [...last.querySelectorAll(sels)]
          .map((el) => (el.getAttribute('aria-label') || el.innerText || '').trim())
          .filter(Boolean)
      })
      return sanitizeActivity(lines)
    } catch { return [] }
  }

  /** Send a prompt and wait for the full assistant reply. */
  async chat(prompt, opts = {}) {
    return this._serial(() => { if (opts.onStart) opts.onStart(); return this._run(prompt, opts) }, 'turn-atomic')
  }

  /**
   * Same as chat(), but streams incremental text.
   * @param {(fullText:string)=>void} opts.onDelta called with the cumulative reply text
   */
  async chatStream(prompt, opts = {}) {
    return this._serial(() => { if (opts.onStart) opts.onStart(); return this._run(prompt, opts) }, 'turn-atomic')
  }

  /** Send a prompt without waiting for the reply. Pair with waitForReply(). */
  async send(prompt, opts = {}) {
    return this._serial(() => this._send(prompt, opts), 'turn-start')
  }

  /** Wait for the reply to the most recent send() to finish. */
  async waitForReply(opts = {}) {
    return this._serial(() => this._waitForReply(opts), 'turn-wait')
  }

  /**
   * Stop the running turn (browser-watch parity, round 8). Runs on the
   * READ queue on purpose: a long turn holds _serial for its whole
   * wait, so a serial stop could never land until the turn ended.
   * Clicking stop is a write, but it is the owner's cancel of their
   * own turn; the wait loop observes the stop button disappearing
   * and returns whatever partial reply exists.
   */
  async stopTurn() {
    return this._readSerial(async () => {
      const p = await this.requirePage()
      const btn = p.locator(SELECTORS.stopButton).first()
      const visible = await btn.isVisible().catch(() => false)
      if (!visible) return { stopped: false, reason: 'no turn running' }
      await btn.click({ timeout: 5000 })
      return { stopped: true, threadUrl: p.url() }
    })
  }

  /**
   * Read only the assistant messages that arrived since the last read
   * (delta read). A full readChat() resets the baseline, so a delta after
   * it returns only what came after.
   */
  async readDelta() {
    return this._readSerial(() => this._readDelta())
  }

  async _readDelta() {
    // Relay poll during a targeted send must never navigate: scrape
    // only. If the page died mid-send, defer — relaunch+gotoApp here
    // would move the send ambient; the send path owns recovery.
    if (this._navLock > 0 && !this.isRunning()) {
      throw new Error('delta read deferred: send in progress and page not running')
    }
    try {
      return await this._readDeltaOnce()
    } catch (e) {
      if (!isTargetDeadError(e)) throw e
      this._markTargetDead(e)
      const since = this._lastDeltaCount
      const r = await this._readDeltaOnce() // requirePage relaunches the crashed browser
      // close() during relaunch zeroed the baseline; if the retry read
      // from 0 it re-returned old messages — the daemon drops stale
      // batches, but keep the baseline monotonic here regardless.
      if (since > 0 && this._lastDeltaCount < since) this._lastDeltaCount = since
      return r
    }
  }

  async _readDeltaOnce() {
    const p = await this.requirePage()
    const since = this._lastDeltaCount || 0
    // Same cold-render hazard as _send's baseline: on a cold browser
    // the transcript renders in bursts, so a count taken mid-render
    // undercounts and the late-rendered old messages then come back as
    // "new" on the next delta read. Wait for the count to hold still
    // for two consecutive polls before slicing.
    let count = await p.locator(SELECTORS.assistant).count()
    let stablePolls = 0
    for (let i = 0; i < 10 && stablePolls < 2; i++) {
      await sleep(500)
      const n = await p.locator(SELECTORS.assistant).count()
      if (n === count) stablePolls++
      else { count = n; stablePolls = 0 }
    }
    // Read ALL messages in DOM order (role + text) and attribute each new
    // assistant message to the user message before it. See attributeDelta.
    const all = await p.locator(SELECTORS.message).evaluateAll((els) =>
      els.map((el) => ({
        role: el.getAttribute('data-message-role'),
        // Same role-prefix strip as _readChat: the DOM text carries
        // "You:" (user) / "Assistant message:" (assistant) labels, and
        // without stripping them promptDigest() never matches a prompt
        // _send recorded, so every shim-sent reply reads browser-origin
        // (live proof 2026-11-20, DEBUG_PROBE_TWO: inSet=false).
        text: (el.innerText || '').replace(/^(You:|User message:|Assistant message:)\s*/i, '').trim(),
      })),
    )
    const { messages: items, origins } = attributeDelta(all, since, this._sentPromptDigests)
    // Baseline must be the assistant count actually read, not the count
    // sampled before evaluateAll: a message that rendered in between is
    // returned again on the next read (duplicate relay), and one that
    // unmounted is skipped (silent loss).
    this._lastDeltaCount = all.reduce((n, m) => n + (m.role === 'assistant' ? 1 : 0), 0)
    return { messages: items, origins, count: items.length, threadUrl: p.url() }
  }

  // ---------------------------------------------------------- approvals

  /**
   * Return the pending approval card's text, or null when Muse is not
   * waiting for a decision. The pending card is the newest approval card
   * that still has an enabled button.
   *
   * 2026-12-01 cards fix: the return is now structured, not just the
   * bare card text. `approval` is still the card text (unchanged, so
   * every existing caller keeps working); `title` is the one-line
   * summary of what is being asked, `buttons` the enabled button
   * labels, and `details` the full request text — which for a
   * single-action card IS the card text, and for a grouped Review-only
   * card ("25 tasks need review") is null here, because that content
   * lives behind Review and this read never clicks. Call
   * getApprovalDetails() for the probed content. Read-only: scrapes
   * the DOM, never types or clicks.
   */
  async getApproval() {
    return this._readSerial(() => this._getApproval())
  }

  async _getApproval() {
    if (this._navLock > 0 && !this.isRunning()) {
      throw new Error('approval read deferred: send in progress and page not running')
    }
    const p = await this.requirePage()
    const found = await p.evaluate((sel) => {
      const cards = [...document.querySelectorAll(sel)].reverse()
      for (const card of cards) {
        const btns = [...card.querySelectorAll('button,[role=button]')].filter(
          (b) => !b.disabled && b.getAttribute('aria-disabled') !== 'true',
        )
        if (btns.length) {
          return {
            text: (card.innerText || '').trim() || null,
            buttons: btns.map((b) => {
              const s = b.innerText != null ? b.innerText : b.textContent || ''
              return String(s).replace(/\s+/g, ' ').trim()
            }),
          }
        }
      }
      return { text: null, buttons: [] }
    }, APPROVAL_CARD_SELECTOR)
    const text = found.text
    const summary = summarizeApprovalCard(text, found.buttons)
    return {
      approval: text,
      needsApproval: !!text,
      threadUrl: p.url(),
      buttons: found.buttons,
      title: summary.title,
      details: summary.details,
      needsReview: summary.needsReview,
    }
  }

  /**
   * Return the FULL approval content, including what hides behind the
   * Review gateway on grouped cards ("25 tasks need review"). Same
   * shape as getApproval(), plus `reviewClicked` (whether the probe
   * opened Review) and `dialogClosed` (whether it got closed again).
   *
   * Runs on the WRITE queue (_serial), NOT the read queue: the probe
   * CLICKS Review, and _readSerial's contract is "reads never type or
   * click". It never clicks a decision button, so it never approves or
   * denies anything — but callers must still treat it as a browser
   * action, not a free poll: cache the result per approval text
   * (tg_panel does) instead of calling it on every refresh.
   */
  async getApprovalDetails() {
    return this._serial(() => this._getApprovalDetails())
  }

  async _getApprovalDetails() {
    const p = await this.requirePage()
    const r = await p.evaluate(readApprovalDetailsInPage, {
      sel: APPROVAL_CARD_SELECTOR,
      stackSel: APPROVAL_STACK_SELECTOR,
    })
    const cardText = r.cardText || null
    const summary = summarizeApprovalCard(cardText, r.buttons)
    let details = summary.details
    if (!details && r.dialogText) {
      // The revealed dialog mixes request text with its buttons
      // ("See details", "Allow once", "Deny"); strip the button lines.
      const stripped = stripApprovalButtonLines(r.dialogText)
      if (stripped) details = stripped
    }
    if (!details && r.stackText && cardText && r.stackText !== cardText) {
      // Fallback: the approval stack sometimes lists items the card
      // itself does not. Only the lines the card does not already have.
      const cardLines = new Set(cardText.split(/\r?\n/).map((l) => l.trim()).filter(Boolean))
      const extra = r.stackText
        .split(/\r?\n/)
        .map((l) => l.trim())
        .filter((l) => l && !cardLines.has(l))
      const stripped = stripApprovalButtonLines(extra.join('\n'))
      if (stripped) details = stripped
    }
    return {
      approval: cardText,
      needsApproval: !!cardText,
      threadUrl: p.url(),
      buttons: r.buttons || [],
      title: deriveApprovalTitle(details || cardText),
      details: details || null,
      needsReview: summary.needsReview,
      reviewClicked: !!r.reviewClicked,
      dialogClosed: !!r.dialogClosed,
    }
  }

  /**
   * Approve or deny the pending approval card. This is the owner's
   * decision: only call it after the owner has told you which to choose
   * for this specific approval. Fails loudly (no guessing) when there is
   * no card or no matching button.
   * @param {boolean} approve
   * @param {{always?:boolean}} [opts] - with always:true, click ONLY an
   * "always" button ("Always allow" / "Always approve" / "Always"),
   * never the scoped one-time button. A plain approve never clicks an
   * "always" button. Button wording is normalised by
   * decideApprovalInPage (muse-approvals.mjs): "Allow once",
   * "Approve for this task", "Always approve", etc. all resolve.
   * A Review-only card is NOT a dead end: its Review button is clicked
   * and the revealed buttons are then decided on, still under the same
   * once/always rules.
   * @returns {Promise<{decided:boolean, action:string, threadUrl:string}>}
   */
  async decideApproval(approve, opts = {}) {
    return this._serial(() => this._decideApproval(approve, opts), 'exempt')
  }

  async _decideApproval(approve, opts = {}) {
    const p = await this.requirePage()
    const always = !!opts.always
    const action = always ? 'always-allow' : approve ? 'approve' : 'deny'
    const arg = { sel: APPROVAL_CARD_SELECTOR, approve: !!approve, always }
    // 1. The card as it stands: click the matching decision button.
    let result = await p.evaluate(decideApprovalInPage, arg)
    if (result.status === 'clicked') {
      return { decided: true, action, threadUrl: p.url() }
    }
    // 2. Review gateway: the card shows only a Review button (the
    // 2026-11-30 stuck case). Click Review, then poll for the revealed
    // decision buttons — in the card, or in a dialog the review opened.
    // The decision still resolves under the same once/always rules.
    if (result.status === 'review') {
      const opened = await p.evaluate(decideApprovalInPage, { ...arg, mode: 'review' })
      if (opened.status === 'review-clicked') {
        for (let i = 0; i < 8; i++) {
          await sleep(700)
          result = await p.evaluate(decideApprovalInPage, { ...arg, mode: 'anywhere' })
          if (result.status === 'clicked') {
            return { decided: true, action, threadUrl: p.url() }
          }
          if (result.status === 'nocard') break
          // 'nobutton' while the reveal is still settling: keep polling
          // until the attempts run out, then fall through to the error.
        }
      } else if (opened.status === 'clicked') {
        return { decided: true, action, threadUrl: p.url() }
      }
    }
    if (result.status === 'nocard') throw new Error('no approval card on the page')
    if (result.status === 'nobutton' || result.status === 'review') {
      const labels = (result.labels || []).filter(Boolean).join(', ') || 'none'
      throw new Error(`no matching ${action} button on the approval card (buttons: ${labels}); the card was left untouched`)
    }
    throw new Error(`unexpected approval decide result: ${result.status || 'unknown'}`)
  }

  /**
   * Fill a credential into Muse's Secure Store (Settings -> Secure store
   * -> Add). Opens the settings dialog, fills URL / Username / Password,
   * submits, and verifies the new entry appears in the store list.
   * The store is server-side; a successful fill writes to the owner's
   * Muse account. Fails loudly (no guessing, no partial write) when any
   * step does not behave as observed live 2026-11-24.
   * Never logs or includes the password (or username) in any message.
   * @param {{site:string, username:string, password:string}} creds
   * @returns {Promise<{ok:true, site:string, username:string, threadUrl:string}>}
   */
  async fillSecureStore({ site, username, password } = {}) {
    return this._serial(() => this._fillSecureStore({ site, username, password }))
  }

  /**
   * Open Settings -> Secure store tab. Shared by fill / delete / count.
   * Opens the dock "more" menu, clicks Settings, then the Secure store
   * tab; leaves the settings dialog open on the tab. Extracted verbatim
   * from _fillSecureStore steps 1-3 (2026-11-30) so the fill path is
   * unchanged; the fill E2E re-run re-proves it live.
   */
  async _openSecureStoreTab(p) {
    await this.gotoApp()

    // 1. open the dock "more" menu. Two live quirks (verified 2026-11-30):
    // (a) the button sits under an inert dock container until the dock is
    // hovered — a bare click while inert does nothing, so hover first and
    // let the reveal clear `inert`; (b) the Radix menu trigger only opens
    // on a real pointer event, so a synthetic el.click() leaves
    // aria-expanded=false and no [role="menu"]. Use mouse.move + a short
    // dwell + mouse.click (not locator.click, whose post-click wait for
    // scheduled navigations hung here once).
    const dockMoreBox = await p.locator(SELECTORS.dockMore).first().boundingBox()
    if (!dockMoreBox) throw new Error('secure store: dock more button not found')
    const dockMoreX = dockMoreBox.x + dockMoreBox.width / 2
    const dockMoreY = dockMoreBox.y + dockMoreBox.height / 2
    // Hover to reveal the dock, then POLL until the `inert` ancestor is
    // gone: the reveal timing varies run to run (a fixed 800-1500ms dwell
    // passed once and failed once), and a click while inert is a no-op.
    await p.mouse.move(dockMoreX, dockMoreY)
    let revealed = false
    for (let i = 0; i < 12; i++) {
      const inertGone = await p.evaluate((sel) => {
        const el = document.querySelector(sel)
        if (!el) return false
        let n = el
        while (n) {
          if (n.hasAttribute && n.hasAttribute('inert')) return false
          n = n.parentElement
        }
        return true
      }, SELECTORS.dockMore)
      if (inertGone) { revealed = true; break }
      await sleep(500)
    }
    if (!revealed) throw new Error('secure store: dock more button stayed inert after hover')
    // Click, retrying until the menu actually appears.
    let menuOpened = false
    for (let attempt = 0; attempt < 3 && !menuOpened; attempt++) {
      await p.mouse.click(dockMoreX, dockMoreY)
      try {
        await p.waitForSelector('[role="menu"]', { state: 'visible', timeout: 3000 })
        menuOpened = true
      } catch {
        await p.mouse.move(dockMoreX, dockMoreY)
        await sleep(800)
      }
    }
    if (!menuOpened) throw new Error('secure store: dock menu did not open after clicking the more button')

    // 2. click the "Settings" menu item. Its text is "Settings" plus the
    // "Ctrl+," shortcut hint, so match on a starts-with, never an exact
    // anchor. The menu is flaky live (it has closed between open and click
    // in one run), so retry the whole open-menu -> click-Settings round up
    // to 3 times, clicking by coordinates (locator.click hung once on its
    // post-click wait for scheduled navigations).
    const menuIsOpen = () => p.evaluate(() => {
      const m = document.querySelector('[role="menu"]')
      if (!m) return false
      const r = m.getBoundingClientRect()
      return r.width > 0 && r.height > 0 && getComputedStyle(m).visibility !== 'hidden'
    })
    const openDockMenu = async () => {
      await p.mouse.move(dockMoreX, dockMoreY)
      await sleep(500)
      await p.mouse.click(dockMoreX, dockMoreY)
      for (let i = 0; i < 10; i++) {
        if (await menuIsOpen()) return true
        await sleep(300)
      }
      return false
    }
    let dialogOpened = false
    for (let round = 0; round < 3 && !dialogOpened; round++) {
      if (!(await menuIsOpen()) && !(await openDockMenu())) continue
      const settingsBox = await p.locator('[role="menuitem"]').filter({ hasText: /^Settings/ }).first().boundingBox().catch(() => null)
      if (!settingsBox) continue
      await p.mouse.click(settingsBox.x + settingsBox.width / 2, settingsBox.y + settingsBox.height / 2)
      try {
        await p.waitForSelector('[role="dialog"]', { state: 'visible', timeout: 5000 })
        dialogOpened = true
      } catch {
        // dialog did not appear; menu probably closed — retry the round
      }
    }
    if (!dialogOpened) throw new Error('secure store: Settings dialog did not open after clicking the Settings menu item')

    // 3. click the "Secure store" tab inside the dialog (by coordinates,
    // same locator.click navigation-wait reason as above)
    const secureStoreTabBox = await p.locator('[role="dialog"] button').filter({ hasText: /^Secure store/ }).first().boundingBox()
    if (!secureStoreTabBox) throw new Error('secure store: Secure store tab not found')
    await p.mouse.click(secureStoreTabBox.x + secureStoreTabBox.width / 2, secureStoreTabBox.y + secureStoreTabBox.height / 2)
    await p.waitForSelector(SELECTORS.secureStoreAddOpen, { state: 'visible', timeout: 10000 })
  }

  async _fillSecureStore({ site, username, password } = {}) {
    const isFilled = (v) => typeof v === 'string' && v.trim().length > 0
    if (!isFilled(site) || !isFilled(username) || !isFilled(password)) {
      throw new Error('secure store fill: site, username and password are all required')
    }

    const p = await this.requirePage()

    try {
      await this._openSecureStoreTab(p)

      // 4. count existing entries for this site (verification baseline)
      // The store list displays the site WITHOUT the scheme (verified live
      // 2026-11-30: "https://example.invalid" shows as "example.invalid"),
      // so an exact match on the entered URL never lands. Compare against
      // both the entered URL and the scheme-stripped form.
      const displaySite = displaySiteFor(site)
      const countForSite = () => p.evaluate(({ sel, site: s, display: d }) => {
        return Array.from(document.querySelectorAll(sel))
          .filter((el) => {
            const t = (el.innerText || '').trim()
            return t === s || t === d
          }).length
      }, { sel: SELECTORS.secureStoreEntrySite, site, display: displaySite })
      const before = await countForSite()

      // 5. open the add-entry form
      await p.evaluate((sel) => {
        const el = document.querySelector(sel)
        if (!el) throw new Error('secure store fill: secure store add button not found')
        el.click()
      }, SELECTORS.secureStoreAddOpen)
      await p.waitForSelector(SELECTORS.secureStoreUrlInput, { state: 'visible', timeout: 10000 })

      // 6. fill the three fields (Playwright fill, never typed)
      await p.locator(SELECTORS.secureStoreUrlInput).fill(site)
      await p.locator(SELECTORS.secureStoreUsernameInput).fill(username)
      await p.locator(SELECTORS.secureStorePasswordInput).fill(password)

      // 7. wait for the Add submit to become enabled
      const submitEnabled = () => p.evaluate((sel) => {
        const el = document.querySelector(sel)
        return !!el && !el.disabled
      }, SELECTORS.secureStoreAddSubmit)

      let enabled = false
      const enableDeadline = Date.now() + 10000
      while (Date.now() < enableDeadline) {
        if (await submitEnabled()) { enabled = true; break }
        await sleep(250)
      }
      if (!enabled) {
        throw new Error('secure store fill: Add stayed disabled after filling all fields')
      }

      // 8. submit, then wait for the form to close AND the new row to land
      await p.evaluate((sel) => {
        const el = document.querySelector(sel)
        if (!el) throw new Error('secure store fill: secure store submit button not found')
        el.click()
      }, SELECTORS.secureStoreAddSubmit)

      let landed = false
      const landDeadline = Date.now() + 15000
      while (Date.now() < landDeadline) {
        // The form is "gone" when the Password input is absent OR hidden.
        // The real UI unmounts the form (absent); a hidden form also counts.
        // locator.count() would still see a hidden input, so use isVisible().
        const formGone = !(await p.locator(SELECTORS.secureStorePasswordInput).isVisible())
        const after = await countForSite()
        if (formGone && after === before + 1) { landed = true; break }
        await sleep(500)
      }
      if (!landed) {
        throw new Error(`secure store fill: new entry for ${site} did not appear in the Secure Store list after submit`)
      }

      // 9. close the Settings dialog. "Gone" means absent OR hidden:
      // the real UI unmounts the dialog, a hidden dialog is equally closed.
      try { await p.keyboard.press('Escape') } catch {}
      const dialogGone = async () => !(await p.locator('[role="dialog"]').first().isVisible())
      const closeDeadline = Date.now() + 2000
      while (Date.now() < closeDeadline) {
        if (await dialogGone()) break
        await sleep(250)
      }
      if (!(await dialogGone())) {
        try {
          const closeBtn = p.locator('[role="dialog"] button').filter({ hasText: /^Close/ }).first()
          if (await closeBtn.count()) {
            await closeBtn.click()
            const closeDeadline2 = Date.now() + 2000
            while (Date.now() < closeDeadline2) {
              if (await dialogGone()) break
              await sleep(250)
            }
          }
        } catch {}
      }

      return { ok: true, site, username, threadUrl: p.url() }
    } catch (err) {
      // best-effort cleanup; never surface field values
      try { await p.keyboard.press('Escape') } catch {}
      throw err
    }
  }


  /**
   * Count Secure Store entries for a site (Settings -> Secure store list).
   * Read-only probe of the store list: opens the dialog, counts rows whose
   * site matches (scheme-stripped, same rule as fill). The username is
   * NOT used for narrowing: the list masks usernames, so it cannot match
   * them. Closes the dialog.
   * @param {{site:string, username?:string}} q
   * @returns {Promise<{ok:true, site:string, count:number}>}
   */
  async countSecureStoreEntries({ site, username } = {}) {
    return this._serial(() => this._countSecureStoreEntries({ site, username }))
  }

  async _countSecureStoreEntries({ site, username } = {}) {
    if (typeof site !== 'string' || !site.trim()) {
      throw new Error('secure store count: site is required')
    }
    const p = await this.requirePage()
    try {
      await this._openSecureStoreTab(p)
      const count = await this._countEntriesForSite(p, site)
      await this._closeSettingsDialog(p)
      return { ok: true, site, count }
    } catch (err) {
      try { await this._closeSettingsDialog(p) } catch {}
      throw err
    }
  }

  /**
   * Delete one Secure Store entry (Settings -> Secure store -> entry detail
   * -> Delete). Opens the entry's detail view, clicks Delete, answers a
   * confirmation dialog if one appears, and verifies the entry is gone by
   * closing the dialog, reopening the tab, and recounting. Fails loudly
   * when the entry is not found or does not disappear. Never logs the
   * username.
   * @param {{site:string, username:string}} creds
   * @returns {Promise<{ok:true, site:string, deleted:number, remaining:number}>}
   */
  async deleteSecureStore({ site, username } = {}) {
    return this._serial(() => this._deleteSecureStore({ site, username }))
  }

  async _deleteSecureStore({ site, username } = {}) {
    const isFilled = (v) => typeof v === 'string' && v.trim().length > 0
    if (!isFilled(site) || !isFilled(username)) {
      throw new Error('secure store delete: site and username are both required')
    }
    const p = await this.requirePage()
    try {
      await this._openSecureStoreTab(p)
      const before = await this._countEntriesForSite(p, site)
      if (before === 0) {
        throw new Error(`secure store delete: no entry for ${site} in the Secure Store list`)
      }
      if (before > 1) {
        throw new Error(`secure store delete: ${before} entries for ${site} — ambiguous, refusing to pick one`)
      }

      // Open the entry's detail view: click the matching list row (the
      // site-identity element, or its closest clickable ancestor). When
      // several rows share a site, prefer the row whose text also holds
      // the username.
      const opened = await p.evaluate(({ sel, site: s, display: d }) => {
        const els = Array.from(document.querySelectorAll(sel)).filter((el) => {
          const t = (el.innerText || '').trim()
          return t === s || t === d
        })
        if (!els.length) return false
        // The list masks usernames (e.g. "d***y"), so a row cannot be
        // picked by username here; the detail view is the check, done
        // after opening the row (Username input, when it exposes one).
        // Ambiguity is already refused above (before > 1), so els[0]
        // is the only row for this site.
        const target = els[0]
        let clickable = target
        let n = target
        while (n && n !== document.body) {
          if (n.tagName === 'BUTTON' || n.getAttribute('role') === 'button' || n.tagName === 'A' || n.hasAttribute('tabindex')) { clickable = n; break }
          n = n.parentElement
        }
        clickable.click()
        return true
      }, { sel: SELECTORS.secureStoreEntrySite, site, display: displaySiteFor(site) })
      if (!opened) throw new Error(`secure store delete: entry row for ${site} not found`)

      // Wait for the detail view (Delete button), then click Delete.
      await p.waitForSelector(SELECTORS.secureStoreDelete, { state: 'visible', timeout: 10000 })
      // Verify the opened entry when the detail view exposes the
      // username: if a Username input is present its value must match.
      // (No input: the row is site-unique per the guard above, so the
      // site alone identifies it.)
      if (await p.locator(SELECTORS.secureStoreUsernameInput).count()) {
        const detailUsername = await p.locator(SELECTORS.secureStoreUsernameInput).inputValue()
        if (detailUsername !== username) {
          throw new Error(`secure store delete: detail view username does not match the requested entry for ${site}`)
        }
      }
      await p.evaluate((sel) => {
        const el = document.querySelector(sel)
        if (!el) throw new Error('secure store delete: delete button not found')
        el.click()
      }, SELECTORS.secureStoreDelete)

      // A confirmation dialog may or may not appear: poll until the entry
      // is gone from the list; if an alertdialog with a confirm button
      // shows up meanwhile, click it once and keep polling. (The count
      // can also drop just because the detail view unmounts the list, so
      // this poll is only a fast path — the reopen-and-recount below is
      // the real verification.)
      let confirmClicked = false
      const deadline = Date.now() + 15000
      while (Date.now() < deadline) {
        const after = await this._countEntriesForSite(p, site)
        if (after === before - 1) break
        if (!confirmClicked) {
          const clicked = await p.evaluate(() => {
            const dlg = document.querySelector('[role="alertdialog"]')
            if (!dlg) return false
            const btns = Array.from(dlg.querySelectorAll('button'))
            const confirm = btns.find((b) => /^(delete|confirm|remove|yes)/i.test((b.innerText || '').trim()))
            if (!confirm) return false
            confirm.click()
            return true
          })
          if (clicked) confirmClicked = true
        }
        await sleep(500)
      }

      // Real verification: close the dialog, reopen the tab, recount.
      await this._closeSettingsDialog(p)
      await this._openSecureStoreTab(p)
      const remaining = await this._countEntriesForSite(p, site)
      await this._closeSettingsDialog(p)
      if (remaining !== before - 1) {
        throw new Error(`secure store delete: entry for ${site} still in the list after delete (before=${before}, after=${remaining})`)
      }
      return { ok: true, site, deleted: 1, remaining }
    } catch (err) {
      try { await this._closeSettingsDialog(p) } catch {}
      throw err
    }
  }

  /**
   * Count list rows for a site. Assumes the Secure store tab is already
   * open. Pure DOM count — the list shows the site without its scheme,
   * and masks usernames, so only the site can be matched here.
   */
  async _countEntriesForSite(p, site) {
    return p.evaluate(({ sel, site: s, display: d }) => {
      return Array.from(document.querySelectorAll(sel)).filter((el) => {
        const t = (el.innerText || '').trim()
        return t === s || t === d
      }).length
    }, { sel: SELECTORS.secureStoreEntrySite, site, display: displaySiteFor(site) })
  }

  /** Best-effort close of the Settings dialog (Escape, then Close button). */
  async _closeSettingsDialog(p) {
    try { await p.keyboard.press('Escape') } catch {}
    const dialogGone = async () => !(await p.locator('[role="dialog"]').first().isVisible())
    const deadline = Date.now() + 2000
    while (Date.now() < deadline) {
      if (await dialogGone()) break
      await sleep(250)
    }
    if (!(await dialogGone())) {
      try {
        const closeBtn = p.locator('[role="dialog"] button').filter({ hasText: /^Close/ }).first()
        if (await closeBtn.count()) {
          await closeBtn.click()
          const deadline2 = Date.now() + 2000
          while (Date.now() < deadline2) {
            if (await dialogGone()) break
            await sleep(250)
          }
        }
      } catch {}
    }
  }

  // ---------------------------------------------------------- speech (voice)

  /**
   * Generate a voice clip with Muse's own voice tool and save it as an MP3.
   * Sends the speech prompt in a NEW thread (so it doesn't pollute the
   * current conversation), waits for the audio card, clicks Play, fetches
   * the blob URL, and saves the MP3.
   * @returns {Promise<{file:string, bytes:number, voice:string, speed:number, mime:string, threadUrl:string, reply:string}>}
   */
  async generateSpeech(text, opts = {}) {
    // Cache hit + in-flight dedupe BEFORE _serial: a cached clip must not
    // queue behind a 20-25s generation (or a chat turn), and identical
    // concurrent requests share one generation. No browser work here, so
    // the _serial invariant is untouched.
    const hit = this._speechCacheHit(text, opts)
    if (hit) return hit
    const key = hit === null ? null : this._speechCacheKey(text, opts)
    if (key && this._speechInFlight?.has(key)) return this._speechInFlight.get(key)
    const run = this._serial(() => this._generateSpeech(text, opts), 'turn-atomic')
    if (key) {
      ;(this._speechInFlight ??= new Map()).set(key, run)
      run.finally(() => { if (this._speechInFlight.get(key) === run) this._speechInFlight.delete(key) })
        .catch(() => {})
    }
    return run
  }

  _speechCacheKey(text, { voice = DEFAULT_VOICE, speed = DEFAULT_SPEED, outDir, clean = true } = {}) {
    const cleanText = clean ? cleanForSpeech(text) : String(text || '').trim()
    if (!cleanText) return null
    const cacheDir = outDir || path.join(__dirname, 'speech')
    const hash = createHash('sha256')
      .update(`${voice}|${speed}|${cleanText}`, 'utf8').digest('hex').slice(0, 24)
    return path.join(cacheDir, `tts-${hash}.mp3`)
  }

  _speechCacheHit(text, opts = {}) {
    const cacheFile = this._speechCacheKey(text, opts)
    if (!cacheFile) return null
    try {
      const st = fs.statSync(cacheFile)
      if (st.size >= 1000) {
        const { voice = DEFAULT_VOICE, speed = DEFAULT_SPEED } = opts
        return { file: cacheFile, bytes: st.size,
                 voice: String(voice || DEFAULT_VOICE),
                 speed: Math.min(Math.max(Number(speed) || DEFAULT_SPEED, 1), 200),
                 mime: 'audio/mpeg', threadUrl: '', reply: '', cached: true }
      }
    } catch { /* cache miss */ }
    return false
  }

  async _generateSpeech(text, { voice = DEFAULT_VOICE, speed = DEFAULT_SPEED, timeoutMs = 180000, outDir, clean = true } = {}) {
    const cleanText = clean ? cleanForSpeech(text) : String(text || '').trim()
    if (!cleanText) throw new Error('nothing speakable in the text')
    // TTS cache: identical text+voice+speed never pays the ~25s
    // browser generation turn twice. Cache file is content-addressed.
    const cacheDir = outDir || path.join(__dirname, 'speech')
    const cacheKey = createHash('sha256')
      .update(`${voice}|${speed}|${cleanText}`, 'utf8').digest('hex').slice(0, 24)
    const cacheFile = path.join(cacheDir, `tts-${cacheKey}.mp3`)
    try {
      const st = fs.statSync(cacheFile)
      if (st.size >= 1000) {
        return { file: cacheFile, bytes: st.size,
                 voice: String(voice || DEFAULT_VOICE),
                 speed: Math.min(Math.max(Number(speed) || DEFAULT_SPEED, 1), 200),
                 mime: 'audio/mpeg', threadUrl: '', reply: '', cached: true }
      }
    } catch { /* cache miss: generate below */ }
    const prompt = buildSpeechPrompt(cleanText, voice, speed)
    const run = await this._run(prompt, { newThread: true, timeoutMs })

    const p = this.page
    if (!p || p.isClosed()) throw new Error('browser page is not available')
    const card = p.locator(AUDIO_CARD_SELECTOR).last()
    await card.waitFor({ state: 'visible', timeout: 30000 })
    const playBtn = card.locator('button').first()
    await playBtn.click({ timeout: 10000 })

    // Poll for an <audio> element whose currentSrc is a blob: URL.
    let audioUrl = null
    const deadline = Date.now() + 60000
    while (Date.now() < deadline) {
      audioUrl = await p.evaluate(() => {
        const audios = [...document.querySelectorAll('audio')]
        for (const a of audios) {
          const src = a.currentSrc || a.src
          if (src && src.startsWith('blob:')) return src
        }
        return null
      })
      if (audioUrl) break
      await sleep(150)
    }
    if (!audioUrl) throw new Error('no audio blob URL appeared after clicking Play (Muse may not have generated a clip)')

    const data = await p.evaluate(async (url) => {
      try {
        const res = await fetch(url)
        const ab = await res.arrayBuffer()
        const bytes = new Uint8Array(ab)
        let s = ''
        const CH = 0x8000
        for (let i = 0; i < bytes.length; i += CH) s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
        return { ok: res.ok, status: res.status, mime: res.headers.get('content-type') || '', b64: btoa(s), len: bytes.length }
      } catch (e) { return { ok: false, error: String(e) } }
    }, audioUrl)
    if (!data.ok || !data.b64) throw new Error(`failed to fetch audio blob: ${data.error || 'HTTP ' + data.status}`)
    const buf = Buffer.from(data.b64, 'base64')
    if (buf.length < 1000) throw new Error(`audio too small (${buf.length} bytes) — Muse may not have generated a clip`)

    fs.mkdirSync(cacheDir, { recursive: true })
    fs.writeFileSync(cacheFile, buf)
    const file = cacheFile
    return {
      file,
      bytes: buf.length,
      voice: String(voice || DEFAULT_VOICE),
      speed: Math.min(Math.max(Number(speed) || DEFAULT_SPEED, 1), 200),
      mime: data.mime || 'audio/mpeg',
      threadUrl: p.url(),
      reply: (run.reply || '').trim(),
    }
  }

  /**
   * Search Muse's voice catalog (1,202 voices). No browser needed.
   * @param {object} query - {text?, gender?, accent?, tone?, limit?}
   */
  listVoices(query = {}) {
    return searchVoices(query)
  }

  // ---------------------------------------------------------- image / video

  /**
   * Generate an image with Muse's image tool and save it to disk.
   * Sends the prompt in a NEW thread, waits for the image card, downloads
   * the file, and validates it is really an image (magic bytes + size).
   * Muse has no size/style/seed setting: ratio, style, and exclusions are
   * words in the prompt. Takes about a minute.
   * @returns {Promise<{file:string, bytes:number, mime:string, width:number, height:number, threadUrl:string, reply:string}>}
   */
  async generateImage(prompt, opts = {}) {
    return this._serial(() => this._generateImage(prompt, opts), 'turn-atomic')
  }

  async _generateImage(prompt, { timeoutMs = 180000, outDir } = {}) {
    const p_text = String(prompt || '').trim()
    if (!p_text) throw new Error('image prompt is empty')
    const run = await this._run(p_text, { newThread: true, timeoutMs })

    const p = this.page
    if (!p || p.isClosed()) throw new Error('browser page is not available')
    const img = p.locator(IMAGE_CARD_SELECTOR).last()
    await img.waitFor({ state: 'visible', timeout: 60000 })
    const info = await img.evaluate((el) => ({
      src: el.currentSrc || el.src || '',
      width: el.naturalWidth || 0,
      height: el.naturalHeight || 0,
    }))
    if (!info.src) throw new Error('image card appeared but has no source URL')
    const buf = await this._fetchMediaUrl(info.src)
    if (buf.length < 1000) throw new Error(`image too small (${buf.length} bytes) — Muse may not have generated an image`)
    const type = detectImageType(buf)
    if (!type) throw new Error('downloaded file is not a recognized image (magic bytes do not match JPEG/PNG/WebP/GIF)')

    const dir = outDir || path.join(__dirname, 'images')
    fs.mkdirSync(dir, { recursive: true })
    const file = path.join(dir, `${Date.now().toString(36)}${type.ext}`)
    fs.writeFileSync(file, buf)
    return {
      file,
      bytes: buf.length,
      mime: type.mime,
      width: info.width,
      height: info.height,
      threadUrl: p.url(),
      reply: (run.reply || '').trim(),
    }
  }

  /**
   * Generate a short video (~10s, one clip) with Muse's video tool.
   * EXPERIMENTAL and behind the MUSE_ENABLE_VIDEO=1 feature flag: Muse
   * blocks AI video for some accounts/regions and may substitute an
   * animated still. Can take several minutes.
   */
  async generateVideo(prompt, opts = {}) {
    return this._serial(() => this._generateVideo(prompt, opts), 'turn-atomic')
  }

  async _generateVideo(prompt, { timeoutMs = 300000, outDir } = {}) {
    if (!VIDEO_ENABLED) {
      throw new Error('video generation is experimental and disabled (set MUSE_ENABLE_VIDEO=1 to allow it). Muse blocks AI video for some accounts/regions.')
    }
    const p_text = String(prompt || '').trim()
    if (!p_text) throw new Error('video prompt is empty')
    const run = await this._run(p_text, { newThread: true, timeoutMs })

    const p = this.page
    if (!p || p.isClosed()) throw new Error('browser page is not available')
    const vid = p.locator(VIDEO_CARD_SELECTOR).last()
    await vid.waitFor({ state: 'visible', timeout: 120000 })
    const info = await vid.evaluate((el) => ({
      src: el.currentSrc || el.src || '',
      width: el.videoWidth || 0,
      height: el.videoHeight || 0,
      duration: el.duration || 0,
    }))
    if (!info.src) throw new Error('video card appeared but has no source URL')
    const buf = await this._fetchMediaUrl(info.src)
    if (buf.length < 1000) throw new Error(`video too small (${buf.length} bytes) — Muse may not have generated a video`)
    const type = detectVideoType(buf)
    if (!type) throw new Error('downloaded file is not a recognized video (magic bytes do not match MP4/WebM)')

    const dir = outDir || path.join(__dirname, 'videos')
    fs.mkdirSync(dir, { recursive: true })
    const file = path.join(dir, `${Date.now().toString(36)}${type.ext}`)
    fs.writeFileSync(file, buf)
    return {
      file,
      bytes: buf.length,
      mime: type.mime,
      width: info.width,
      height: info.height,
      duration: info.duration,
      threadUrl: p.url(),
      reply: (run.reply || '').trim(),
    }
  }

  /** Fetch a media URL (blob: or https:) from inside the page, return a Buffer. */
  async _fetchMediaUrl(url) {
    const p = this.page
    if (p && !p.isClosed()) {
      const r = await p.evaluate(async (u) => {
        try {
          const res = await fetch(u)
          const ab = await res.arrayBuffer()
          const bytes = new Uint8Array(ab)
          let s = ''
          const CH = 0x8000
          for (let i = 0; i < bytes.length; i += CH) s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
          return { ok: res.ok, status: res.status, mime: res.headers.get('content-type') || '', b64: btoa(s), len: bytes.length }
        } catch (e) { return { ok: false, error: String(e) } }
      }, url)
      if (r && r.ok && r.b64) return Buffer.from(r.b64, 'base64')
      if (r && r.error) throw new Error(r.error)
    }
    const res = await fetch(url)
    if (!res.ok) throw new Error(`HTTP ${res.status} fetching ${url.slice(0, 60)}`)
    return Buffer.from(await res.arrayBuffer())
  }

  async readLast() {
    return this._serial(() => this._readLast())
  }

  async _readLast() {
    const p = await this.requirePage()
    await this.gotoApp()
    const n = await p.locator(SELECTORS.assistant).count()
    if (!n) return { reply: '', messages: [], threadUrl: p.url() }
    const reply = await p.locator(SELECTORS.assistant).last().innerText().catch(() => '')
    return { reply: reply.trim(), messages: [reply.trim()], threadUrl: p.url() }
  }

  /** List the chats shown in the Muse sidebar (Main chat, Channels, Side chats). */
  /** Pre-warm: browser up + app rendered enough for a turn, WITHOUT
   * paying listChats' sidebar-row wait (up to 15s + 2s retry — the
   * 28.4s pre-warm measured 2026-12-21). Races composer vs first
   * sidebar row, capped; returns stage timings for the log. Not
   * wrapped in _serial: a real turn arriving mid-warm joins the
   * launch (deduped) instead of queueing behind sidebar hydration. */
  async warmUp({ capMs = 8000 } = {}) {
    const t0 = Date.now()
    const p = await this.requirePage()
    const launchMs = Date.now() - t0
    await this.gotoApp()
    const gotoMs = Date.now() - t0 - launchMs
    let ready = 'cap'
    try {
      ready = await Promise.race([
        p.locator(SELECTORS.editor).first()
          .waitFor({ state: 'visible', timeout: capMs }).then(() => 'composer'),
        p.locator(SELECTORS.threadRow).first()
          .waitFor({ state: 'attached', timeout: capMs }).then(() => 'sidebar'),
      ])
    } catch { ready = 'cap' }
    return { launchMs, gotoMs, readyMs: Date.now() - t0 - launchMs - gotoMs,
             ready, totalMs: Date.now() - t0 }
  }

  async listChats(query) {
    return this._serial(() => this._listChats(query))
  }

  async _listChats(query) {
    if (this._opLabel !== 'send') this._opLabel = 'listChats'
    let p = await this.requirePage()
    await this.gotoApp()
    // Same hydration gate as _openChat: the React sidebar renders its rows
    // asynchronously after domcontentloaded, so a fixed sleep can read an
    // empty list on a cold browser. Wait (bounded) for the first row.
    await p.locator(SELECTORS.threadRow).first().waitFor({ state: 'attached', timeout: 15000 }).catch(() => {})
    let chats
    try {
      chats = await this._readThreadRows(p)
      // Re-clean on the Node side: the page-context chain above is a
      // copy of cleanThreadTitle and must never be the only cleaner —
      // a relative-time suffix ("Telegram 14h") must not survive here
      // even if the inlined copy drifts. cleanThreadTitle is idempotent.
      chats = chats.map((c) => ({ ...c, title: cleanThreadTitle(c.title) })).filter((c) => c.title)
      if (chats.length === 0) {
        // One bounded retry: the sidebar can still be hydrating even after the
        // first-row wait resolves or times out. Re-read once, then accept the
        // result (even if still empty) so this never loops.
        await sleep(2000)
        chats = await this._readThreadRows(p)
        chats = chats.map((c) => ({ ...c, title: cleanThreadTitle(c.title) })).filter((c) => c.title)
      }
    } catch (e) {
      // Cold-start race: the daemon's idle-close can shut the browser
      // mid-read (it does not know the shim is using it), so evaluateAll
      // throws "Target page, context or browser has been closed". Re-warm
      // once and re-read; any other error, or a second failure, propagates.
      if (!isTargetDeadError(e)) throw e
      this._markTargetDead(e)
      p = await this.requirePage()
      await this.gotoApp()
      chats = await this._readThreadRows(p)
      chats = chats.map((c) => ({ ...c, title: cleanThreadTitle(c.title) })).filter((c) => c.title)
    }
    if (chats.length === 0) {
      // Distinguish a genuine empty account from a page that never rendered.
      // The waits above already elapsed, so this is a plain count (no wait):
      // if the composer/editor exists the app loaded and the list is truly
      // empty; if it does not, the page never rendered and this is a failure.
      const editorCount = await p.locator(SELECTORS.editor).count()
      if (editorCount === 0) throw new Error("sidebar did not render")
    }
    if (query) {
      const q = String(query).toLowerCase()
      chats = chats.filter((c) => c.title.toLowerCase().includes(q))
    }
    return { chats, threadUrl: p.url() }
  }

  async _readThreadRows(p) {
    return p.locator(SELECTORS.threadRow).evaluateAll((els) =>
      els.map((el, index) => {
        // Runs in the page: the title cleaning is inlined here (module-scope
        // helpers are not visible inside evaluateAll). The chain mirrors
        // cleanThreadTitle, including the trailing relative-time strip
        // ("Telegram 14h" -> "Telegram"); _listChats re-cleans every row
        // with cleanThreadTitle on the Node side too, so a drift here can
        // never leak a time-suffixed title to callers.
        const title = (el.innerText || '').replace(/\s+/g, ' ').replace(/\s*More thread actions\s*$/i, '').replace(/\s*Unread updates\s*$/i, '').replace(/(?:^|\s+)(?:just now|\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)|Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|\d{1,2}:\d{2}\s*(?:[AP]M)?)\s*$/i, '').trim()
        // Best-effort stable identity. url is the row's link when the DOM
        // exposes one; id is a thread id only when one is OBSERVED in the
        // DOM (a data-* attribute or a /thread/<uuid> link) — never assumed.
        // index is always present as the fallback addressing key.
        let url = null
        const anchor = el.querySelector('a[href]')
        if (anchor) {
          const href = anchor.href || ''
          if (/^https?:\/\//i.test(href)) url = href
        }
        let id = null
        for (const attr of ['data-thread-id', 'data-chat-id', 'data-id']) {
          const v = el.getAttribute(attr)
          if (v) { id = v; break }
        }
        if (!id && url) {
          const m = url.match(/\/thread\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i)
          if (m) id = m[1]
        }
        return { title, active: el.getAttribute('aria-current') === 'page' || el.getAttribute('aria-selected') === 'true', index, id, url }
      }).filter((c) => c.title),
    )
  }

  /**
   * Open a chat. `target` can be:
   *   - a number         -> chat index from listChats()
   *   - a title/name     -> matched (substring, case-insensitive) against the sidebar
   *   - a thread URL or bare thread id (uuid) -> navigated to directly
   *   - null/undefined   -> the home / main chat
   */
  /** perf-r7: poll a thread-switch predicate until it confirms or the
   *  budget (default 1500 ms) runs out. Returns true when the switch
   *  confirmed, false on timeout — the caller proceeds either way, so a
   *  slow UI costs at most the budget, never the open. A null predicate
   *  (no switch to confirm, e.g. home/main chat) returns false at once.
   */
  async _waitForThreadSwitch(p, switched, timeoutMs = 1500) {
    if (!switched) return false
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      try {
        if (await switched()) return true
      } catch { /* row detached mid-switch; keep polling */ }
      await sleep(100)
    }
    try {
      return await switched()
    } catch {
      return false
    }
  }

  async openChat(target) {
    return this._serial(() => this._openChat(target))
  }

  async _openChat(target) {
    if (this._opLabel !== 'send') this._opLabel = 'openChat'
    // Placeholder (/thread/new) is a provisioning state, not a chat:
    // open a fresh thread instead of switch-confirming against it.
    if (isPlaceholderThreadTarget(target)) return this._newChat()
    const p = await this.requirePage()
    const beforeUrl = p.url()
    // perf-r7: the thread-switch readiness gate (replaces the old fixed
    // sleep(1200)). `switched` is set per branch to whatever proves the
    // click/navigation landed: the clicked row becoming the active row
    // (aria-current/aria-selected, the same attribute _readThreadRows
    // reads) or the URL moving. A same-thread open is already active, so
    // the gate exits immediately; a real switch exits as soon as React
    // flips the row (~100-300 ms live) instead of always paying 1.2 s.
    // If the UI never confirms within the budget, we proceed anyway and
    // waitForComposer() still runs below — the gate can only delay, never
    // fail, the open.
    let switched = null
    const targetUuid = targetThreadUuid(target)
    const targetUrl = targetUuid ? `${APP_ORIGIN}/thread/${targetUuid}` : null
    // Direct goto(/thread/<uuid>) can redirect to main (live
    // 2026-12-21). Retry alternates: sidebar row click by observed
    // thread id, then direct goto again. ensureLandedThread decides.
    const navigateToTarget = async (attempt = 0) => {
      if (attempt === 1) {
        await this.gotoApp()
        await p.locator(SELECTORS.threadRow).first()
          .waitFor({ state: 'attached', timeout: 15000 }).catch(() => {})
        const rows = await this._readThreadRows(p).catch(() => [])
        const hit = rows.find((c) => String(c.id || '').toLowerCase() === targetUuid
          || threadUuidFromUrl(c.url) === targetUuid)
        if (hit) {
          await p.locator(SELECTORS.threadRow).nth(hit.index).click()
          return
        }
      }
      await p.goto(targetUrl, { waitUntil: 'domcontentloaded', timeout: LAUNCH_TIMEOUT })
    }
    const rowActive = (row) => async () => {
      try {
        if (p.url() !== beforeUrl) return true
        const cur = await row.getAttribute('aria-current')
        if (cur === 'page') return true
        const sel = await row.getAttribute('aria-selected')
        return sel === 'true'
      } catch { return false }
    }
    if (target === null || target === undefined || target === '') {
      await this.gotoApp()
    } else if (typeof target === 'number') {
      await this.gotoApp()
      // Wait for at least target+1 sidebar rows to render before
      // indexing. On a fresh page load the React sidebar hydrates
      // async, and indexing before the target row exists throws
      // "chat index N out of range" — waiting only for the first row
      // is not enough when target > 0. The wait is bounded (15 s);
      // if the row never appears the count check below still throws
      // the same error.
      await p.locator(SELECTORS.threadRow).nth(target).waitFor({ state: 'attached', timeout: 15000 }).catch(() => {})
      const row = p.locator(SELECTORS.threadRow).nth(target)
      if (!(await row.count())) throw new Error(`chat index ${target} out of range`)
      await row.click()
      switched = rowActive(row)
    } else {
      const s = String(target).trim()
      if (targetUuid) {
        await navigateToTarget(0)
        switched = async () => threadUuidFromUrl(p.url()) === targetUuid
      } else if (/^https?:\/\//i.test(s)) {
        await p.goto(s, { waitUntil: 'domcontentloaded', timeout: LAUNCH_TIMEOUT })
        switched = async () => p.url() === s
      } else {
        await this.gotoApp()
        // Same hydration wait as the numeric branch: the name match
        // runs against the sidebar rows, which may not have rendered
        // yet on a fresh page load.
        await p.locator(SELECTORS.threadRow).first().waitFor({ state: 'attached', timeout: 15000 }).catch(() => {})
        // r4: hasText is a substring match, so "Project Alpha" also
        // matches "Project Alpha - Tasks" and .first() can open the
        // wrong thread. Prefer an exact cleaned-title match from
        // _readThreadRows; fall back to the substring match below.
        let row = null
        try {
          const rows = await this._readThreadRows(p)
          const want = cleanThreadTitle(s)
          const hit = rows.find((c) => cleanThreadTitle(c.title) === want)
          if (hit) row = p.locator(SELECTORS.threadRow).nth(hit.index)
        } catch {}
        if (!row) row = p.locator(SELECTORS.threadRow, { hasText: s }).first()
        if (!(await row.count())) {
          // Stale-target heal (title bug, 2026-12-01): a target persisted
          // while titles carried a volatile relative time ("Telegram
          // 14h") no longer matches the clean live row ("Telegram").
          // Retry once with the time stripped before failing — the
          // original target stays in the thrown error so logs still show
          // what was actually asked for.
          const cleaned = cleanThreadTitle(s)
          if (cleaned !== '' && cleaned !== s) {
            const retryRow = p.locator(SELECTORS.threadRow, { hasText: cleaned }).first()
            if (await retryRow.count()) {
              await retryRow.click()
              switched = rowActive(retryRow)
            } else {
              throw new Error(`no chat matching "${s}"`)
            }
          } else {
            throw new Error(`no chat matching "${s}"`)
          }
        } else {
          await row.click()
          switched = rowActive(row)
        }
      }
    }
    await this._waitForThreadSwitch(p, switched)
    if (targetUuid) {
      // Strict identity, not "URL changed": redirect-to-main must
      // retry (sidebar click, then goto) and ultimately fail loud.
      await ensureLandedThread({
        targetUuid,
        getUrl: () => p.url(),
        navigate: navigateToTarget,
        attempts: 3,
        waitMs: 4000,
        onAttempt: ({ attempt, landed }) => console.log(
          `[muse-driver] openChat target=${targetUuid} attempt=${attempt} landed=${landed}`),
      })
      await this.waitForComposer(90000, { allowReload: false })
      if (threadUuidFromUrl(p.url()) !== targetUuid) {
        throw new Error(
          `chat switch landed on wrong thread after composer ready: target ${targetUuid}, landed ${p.url()} — refusing to submit ambient`,
        )
      }
      console.log(`[muse-driver] openChat landed=${p.url()} target=${targetUuid}`)
      this._lastDeltaCount = await p.locator(SELECTORS.assistant).count().catch(() => 0)
      this._sentPromptDigests.clear()
      return { ok: true, url: p.url() }
    }
    // Chat-switch fix (2026-12-09): the readiness gate above can only
    // delay, never fail — a click that never landed used to fall through
    // to waitForComposer + readChat on the PREVIOUS thread, silently
    // returning the wrong chat's messages (seen live: "Master Muse"
    // returned Main chat). Verify the switch actually happened; retry
    // the click once, then throw instead of reading the wrong thread.
    // Poll, don't snapshot: the click can land while the sidebar is
    // still settling (rows re-render, aria flips late), so a single
    // read right after the gate can miss a switch that is in fact
    // happening. Exceptions while navigating count as "not yet".
    const verifySwitch = async (budgetMs = 4000) => {
      const deadline = Date.now() + budgetMs
      while (Date.now() < deadline) {
        try {
          const rows = await this._readThreadRows(p)
          const active = rows.find((c) => c.active)
          if (typeof target === 'string') {
            const want = cleanThreadTitle(target)
            if (active && cleanThreadTitle(active.title) === want) return true
            const st = String(target).trim()
            if (/^https?:\/\//i.test(st) && p.url() === st) return true
          } else if (typeof target === 'number') {
            if (active && active.index === target) return true
          } else return true
        } catch {}
        await sleep(150)
      }
      return false
    }
    if (!(await verifySwitch())) {
      try {
        if (typeof target === 'string') {
          const st = String(target).trim()
          if (!/^https?:\/\//i.test(st) && !/^[0-9a-f]{8}-[0-9a-f]{4}-/i.test(st)) {
            const rows2 = await this._readThreadRows(p)
            const hit2 = rows2.find((c) => cleanThreadTitle(c.title) === cleanThreadTitle(target))
            if (hit2) {
              const row2 = p.locator(SELECTORS.threadRow).nth(hit2.index)
              await row2.click()
              await this._waitForThreadSwitch(p, rowActive(row2))
            }
          }
        }
      } catch {}
      if (!(await verifySwitch())) throw new Error(`chat switch did not confirm for "${target}"`)
    }
    await this.waitForComposer()
    // Same baseline reset as _newChat: the thread changed, so the old
    // delta count and prompt digests no longer describe this transcript.
    this._lastDeltaCount = await p.locator(SELECTORS.assistant).count().catch(() => 0)
    this._sentPromptDigests.clear()
    return { ok: true, url: p.url() }
  }

  /** Read messages of the currently open chat. `opts.firstPage` (Mini App
   *  first paint) paints from the DOM window the app already holds and
   *  caps the scroll sweep — older history loads on demand afterwards.
   */
  async readChat(max = 100, offset = 0, opts = {}) {
    return this._serial(() => this._readChat(max, offset, opts))
  }

  /** Combined open+read in ONE serial slot: a chat switch used to take
   *  two queue slots (openChat, then readChat), so any op queued between
   *  them could switch the thread and the read returned the wrong chat,
   *  and switch latency paid queueing twice. The result echoes the
   *  requested target + landed URL so callers can assert identity
   *  before caching/serving (never serve/cache the wrong chat). */
  async openAndReadChat(target, max = 100, offset = 0, opts = {}) {
    return this._serial(async () => {
      if (target !== undefined && target !== null && target !== '') {
        await this._openChat(target)
      }
      const data = await this._readChat(max, offset, opts)
      const out = (data && typeof data === 'object') ? data : { messages: [] }
      out.openedTarget = target === undefined ? null : target
      try { out.landedUrl = this.page ? this.page.url() : null } catch { out.landedUrl = null }
      return out
    })
  }

  async _readChat(max = 100, offset = 0, opts = {}) {
    if (this._opLabel !== 'send') this._opLabel = 'readChat'
    // perf-r7 firstPage: the first paint only needs a viewport-full of
    // the newest messages, not the full 100. The virtualized feed holds
    // ~40 messages per window, so 40 is the paint threshold: if the DOM
    // already holds that many, skip the sweep entirely; otherwise sweep
    // at most 6 steps (was 20) at 250 ms per step (was 400 ms) and stop
    // as soon as the window reaches 40. Older history is NOT lost — the
    // response reports count = window + 1 with partial: true when the
    // sweep was cut short, so the Mini App keeps its Load-older button
    // (its `offset + page >= count` check would otherwise hide it) and
    // pages the rest on demand with offset > 0, which keeps the full
    // 20-step sweep. Non-firstPage reads are byte-for-byte unchanged.
    const firstPage = !!(opts && opts.firstPage)
    const FIRST_PAGE_PAINT_MSGS = 40
    const maxScrollSteps = firstPage ? 6 : 20
    const stepSleepMs = firstPage ? 250 : 400
    const p = await this.requirePage()
    const scrape = () => p.locator(SELECTORS.message).evaluateAll((els) =>
      els
        .map((el) => {
          const text = (el.innerText || '').replace(/^(You:|User message:|Assistant message:)\s*/i, '').trim()
          const media = [...new Set(
            [...el.querySelectorAll('a[href], img[src], video[src], source[src]')]
              .map((n) => n.href || n.currentSrc || n.src || (n.getAttribute && n.getAttribute('src')))
              .filter((u) => u && /^(https?:|blob:)/i.test(u)),
          )]
          // Best-effort timestamp: a <time datetime> descendant, else a
          // data-timestamp attribute. Omitted entirely when neither exists.
          const timeEl = el.querySelector('time[datetime]')
          const ts = timeEl ? timeEl.getAttribute('datetime') : el.getAttribute('data-timestamp')
          const out = { role: el.getAttribute('data-message-role') || '', text, ...(media.length ? { media } : {}) }
          if (ts) out.ts = ts
          return out
        })
        .filter((m) => m.text || (m.media && m.media.length)),
    )
    let all = await scrape()
    const n = max === undefined || max === null ? NaN : Number(max)
    const size = Number.isNaN(n) ? 100 : Math.floor(n)
    const o = Number(offset)
    const off = Number.isFinite(o) && o > 0 ? Math.floor(o) : 0
    // Only a page-1 read resets the delta baseline. Paging back through older
    // messages must not move it, or a later readDelta() would silently drop
    // everything that arrived after the last full read.
    if (off === 0) {
      this._lastDeltaCount = await p.locator(SELECTORS.assistant).count()
    }
    // atTop (RC2 scroll fix v4): true ONLY when the scroll loop ran, the
    // message count AND the first message key both stabilised across two
    // consecutive scrolls in the winning direction, the first DOM message
    // is a user prompt, and we are still at the loading end. A leading
    // assistant message proves the window starts mid-thread, so atTop stays
    // false even when the count stabilised. When no scrolling ran, the
    // beginning is unverified and atTop stays false. scrollDiag reports
    // what the loop actually did, for diagnosis. scrollSign records whether
    // the feed is column-reverse (negative sweep toward -maxTop) or normal
    // (positive sweep toward +maxTop); the loop sweeps both directions with
    // sign-appropriate targets and keeps going only in the direction that
    // actually loads older messages.
    let atTop = false
    let scrollDiag = { scrolled: null, geometry: [], counts: [all.length], firstKeys: [all.length ? 'm0:' + promptDigest(all[0].text || '') : null] }
    const needed = off + size
    // perf-r7: true only when the sweep below ran and observed maxTop
    // == 0 (nothing scrollable: the window is the whole thread). Used
    // for the firstPage count (see budgetCut): an exception mid-sweep
    // must NOT prove completeness.
    let sweepProvedComplete = false
    // perf-r7: a first-page read with a full paint window skips the sweep.
    if (needed > all.length && !(firstPage && all.length >= FIRST_PAGE_PAINT_MSGS)) {
      const preScrollAll = all;
      try {
        const geometry = await p.evaluate(scrollChainGeometry);
        const container = await p.evaluateHandle(pickScrollableElement);
        try {
          let scrolled = null;
          const scrollableRow = geometry.find((row) => row && row.scrollable === true);
          if (scrollableRow) {
            scrolled = scrollableRow.tag + (scrollableRow.role ? '[role=' + scrollableRow.role + ']' : '') + (scrollableRow.cls ? '.' + scrollableRow.cls.split(/\s+/).filter(Boolean).slice(0, 3).join('.') : '');
          }
          scrollDiag.geometry = geometry;
          scrollDiag.scrolled = scrolled;
          const feedFlex = await p.evaluate(feedFlexDirection);
          scrollDiag.feedFlex = feedFlex;
          // RC2 scroll fix v4: in a column-reverse feed Chrome's scrollTop
          // range is [-maxTop, 0] — 0 is the NEWEST end, older content is
          // toward -maxTop, and positive assignments clamp to 0 (live probe
          // 2026-11-26: every v3 step reported actualScrollTop 0, count
          // stuck at 40). Detect the regime from the feed geometry and
          // sweep negative when reversed; positive sweep otherwise.
          const reversed = Array.isArray(feedFlex) && feedFlex.some((row) => row && row.flexDirection === 'column-reverse');
          scrollDiag.scrollSign = reversed ? 'negative' : 'positive';
          const topInfo = await p.evaluate(feedTopSnippet);
          scrollDiag.feedTopSnippet = topInfo.snippet;
          scrollDiag.loadMoreButton = topInfo.loadMore;
          const firstInfo = () => p.locator(SELECTORS.message).first().evaluate((el) => ({ role: el.getAttribute('data-message-role') || '', text: el.innerText || '' })).catch(() => null);
          const firstKeyOf = (info) => (info ? 'm0:' + promptDigest(info.text || '') : null);
          let prevCount = await p.locator(SELECTORS.message).count();
          let prevInfo = await firstInfo();
          let prevKey = firstKeyOf(prevInfo);
          scrollDiag.counts = [prevCount];
          scrollDiag.firstKeys = [prevKey];
          scrollDiag.steps = [];
          scrollDiag.winningDir = null;
          const startTop = await container.evaluate((el) => el.scrollTop);
          const maxTop = await container.evaluate((el) => Math.max(0, el.scrollHeight - el.clientHeight));
          scrollDiag.startTop = startTop;
          scrollDiag.maxTop = maxTop;
          let scrollSets = 0;
          let stabilised = false;
          let grewDown = false;
          let grewUp = false;
          let lastGrewDir = null;
          async function stepTo(dir, target) {
            if (scrollSets >= maxScrollSteps) return { count: prevCount, key: prevKey, grew: false };
            await container.evaluate((el, t) => { el.scrollTop = t; }, target);
            scrollSets++;
            await sleep(stepSleepMs);
            const count = await p.locator(SELECTORS.message).count();
            const info = await firstInfo();
            const key = firstKeyOf(info);
            const actualScrollTop = await container.evaluate((el) => el.scrollTop);
            scrollDiag.counts.push(count);
            scrollDiag.firstKeys.push(key);
            scrollDiag.steps.push({ dir, scrollTop: actualScrollTop, count, firstKey: key });
            // Growth means the DOM window GREW (count rose). A first-key
            // change alone is a slide, not a load: the virtualizer can move
            // the ~40-message window without growing it, and counting a
            // slide as growth would chase the wrong end.
            const grew = count > prevCount;
            prevCount = count;
            prevKey = key;
            prevInfo = info;
            return { count, key, grew };
          }
          if (maxTop > 0) {
            // Sweep DOWN first (toward the loading end), then UP (toward 0).
            // Either direction may be the one that loads older messages;
            // the sweep settles it empirically. In the reverse regime the
            // targets are negative (0 is the newest end, -maxTop the oldest).
            const downTargets = reversed
              ? [-Math.round(maxTop * 0.25), -Math.round(maxTop * 0.5), -Math.round(maxTop * 0.75), -maxTop]
              : [Math.round(maxTop * 0.25), Math.round(maxTop * 0.5), Math.round(maxTop * 0.75), maxTop];
            for (const t of downTargets) {
              if (scrollSets >= maxScrollSteps) break;
              const res = await stepTo('down', t);
              if (res.grew) { grewDown = true; lastGrewDir = 'down'; }
              if (res.count >= needed) break;
              if (firstPage && res.count >= FIRST_PAGE_PAINT_MSGS) break;
            }
            if (scrollSets < maxScrollSteps && prevCount < needed && !(firstPage && prevCount >= FIRST_PAGE_PAINT_MSGS)) {
              const upTargets = reversed
                ? [-Math.round(maxTop * 0.75), -Math.round(maxTop * 0.5), -Math.round(maxTop * 0.25), 0]
                : [Math.round(maxTop * 0.75), Math.round(maxTop * 0.5), Math.round(maxTop * 0.25), 0];
              for (const t of upTargets) {
                if (scrollSets >= maxScrollSteps) break;
                const res = await stepTo('up', t);
                if (res.grew) { grewUp = true; lastGrewDir = 'up'; }
                if (res.count >= needed) break;
                if (firstPage && res.count >= FIRST_PAGE_PAINT_MSGS) break;
              }
            }
            let winDir = null;
            if (grewDown && !grewUp) winDir = 'down';
            else if (grewUp && !grewDown) winDir = 'up';
            else if (grewDown && grewUp) winDir = lastGrewDir;
            scrollDiag.winningDir = winDir;
            // Continue phase: keep stepping to the winning end until the
            // count AND first key are unchanged across two consecutive
            // reads. Stability is judged against the reading BEFORE each
            // step (stepTo already moved prevCount/prevKey), so a flat
            // sweep alone never counts as stabilised. The down target is
            // re-read live each iteration: loading older messages grows
            // scrollHeight, so the initial maxTop goes stale fast.
            if (winDir && prevCount < needed && scrollSets < maxScrollSteps && !(firstPage && prevCount >= FIRST_PAGE_PAINT_MSGS)) {
              let stable = 0;
              while (scrollSets < maxScrollSteps) {
                // Re-read the loading end live each iteration: loading older
                // messages grows scrollHeight, so the initial maxTop goes
                // stale fast. Negative end when reversed, positive otherwise.
                let target = 0;
                if (winDir === 'down') {
                  const liveMax = await container.evaluate((el) => Math.max(0, el.scrollHeight - el.clientHeight));
                  target = reversed ? -liveMax : liveMax;
                }
                const beforeCount = prevCount;
                const beforeKey = prevKey;
                const res = await stepTo(winDir, target);
                if (res.count >= needed) break;
                if (firstPage && res.count >= FIRST_PAGE_PAINT_MSGS) break;
                if (res.count === beforeCount && res.key === beforeKey && res.key !== null) {
                  stable += 1;
                  if (stable >= 2) { stabilised = true; break; }
                } else {
                  stable = 0;
                }
              }
            }
          } else {
            // perf-r7: nothing scrollable — the window already holds the
            // whole thread, so the count below stays exact.
            sweepProvedComplete = true
          }
          const firstRole = (prevInfo && prevInfo.role) || '';
          const firstKeyStable = scrollDiag.firstKeys.length >= 2 && scrollDiag.firstKeys[scrollDiag.firstKeys.length - 1] !== null && scrollDiag.firstKeys[scrollDiag.firstKeys.length - 1] === scrollDiag.firstKeys[scrollDiag.firstKeys.length - 2];
          atTop = isAtThreadTop(firstRole, firstKeyStable, stabilised);
          if (atTop) {
            const actualScrollTop = await container.evaluate((el) => el.scrollTop).catch(() => -1);
            let stillAtEnd = false;
            if (scrollDiag.winningDir === 'down') {
              const liveMax = await container.evaluate((el) => Math.max(0, el.scrollHeight - el.clientHeight)).catch(() => maxTop);
              // Loading end is -liveMax when reversed, +liveMax otherwise.
              stillAtEnd = reversed ? (actualScrollTop <= -liveMax + 2) : (actualScrollTop >= liveMax - 2);
            } else if (scrollDiag.winningDir === 'up') {
              stillAtEnd = (actualScrollTop <= 2);
            }
            if (!stillAtEnd) atTop = false;
          }
          // Re-read while still at the loading end: restoring scroll first
          // can unload the older messages just loaded (see S2).
          all = await scrape();
          await container.evaluate((el) => { el.scrollTop = el.scrollHeight }).catch(() => {});
          await p.evaluate(() => window.scrollTo(0, document.body.scrollHeight)).catch(() => {});
        } finally {
          await container.dispose().catch(() => {});
        }
      } catch (e) {
        // Scrolling must never fail a history read: proceed with the
        // pre-scroll snapshot; atTop stays false.
        all = preScrollAll;
        atTop = false;
        scrollDiag.error = String((e && e.message) || e);
      }
    }
    // Stable per-message key: DOM index within the full list + digest of the
    // text, computed before windowing so keys survive paging. The frontend
    // reconciles its optimistic sent bubble against a re-read by text, and
    // uses the key to tell messages apart.
    // perf-r7 firstPage: when the sweep was cut short by the paint
    // threshold / step budget (window smaller than requested, top not
    // proven), the true total is unknown — reporting count = window
    // would make the Mini App hide Load-older (`offset + page >=
    // count`) and strand the older history. Report window + 1 ("at
    // least one older message may exist") with partial: true; the next
    // on-demand page (offset > 0, full sweep) settles the real total.
    // A first-page read that DID prove the top, or whose sweep found
    // nothing scrollable (maxTop == 0: the window is the whole thread),
    // keeps the exact count.
    // Capture blob bytes NOW while the minting document is open;
    // the URLs die on the next navigation (Mini App image 502s).
    await this._cacheBlobMedia(p, all.flatMap((m) => m.media || []))
    const budgetCut = firstPage && !atTop && all.length < needed && !sweepProvedComplete
    scrollDiag.firstPage = firstPage
    scrollDiag.budgetCut = budgetCut
    scrollDiag.sweepProvedComplete = sweepProvedComplete
    const keyed = all.map((m, i) => ({ ...m, key: `m${i}:${promptDigest(m.text || '')}` }))
    return {
      messages: messageWindow(keyed, size, off),
      count: budgetCut ? all.length + 1 : all.length,
      partial: budgetCut,
      threadUrl: p.url(),
      offset: off,
      max: size,
      atTop,
      scrollDiag,
    }
  }

  /** Fetch one attachment through the logged-in page session.
   *  Mini App image proxy (Apinex consensus: authenticated backend
   *  proxy). Only https muse.ai URLs or blob: (page-scoped) allowed;
   *  size capped; credentials never leave the browser. */
  /** Cache attachment bytes keyed by URL (bounded). blob: URLs are
   *  page-scoped and die on ANY navigation (live 2026-12-22: Mini App
   *  images 502 Failed to fetch after the turn page moved), so bytes
   *  must be captured while the owning document is alive — at scrape
   *  time in _readChat/_chatMedia — and served from here afterwards. */
  _cacheAttachment(url, entry) {
    if (!url || !entry || !entry.b64) return
    this._attachmentCache.delete(url)
    this._attachmentCache.set(url, { ...entry, ts: Date.now() })
    let total = 0
    for (const v of this._attachmentCache.values()) total += v.bytes || 0
    while (this._attachmentCache.size > 24 || total > 64 * 1024 * 1024) {
      const k = this._attachmentCache.keys().next().value
      total -= this._attachmentCache.get(k)?.bytes || 0
      this._attachmentCache.delete(k)
    }
  }

  /** Fetch blob: media bytes in the owning document and cache them.
   *  Called right after a scrape that surfaced the URLs, while the
   *  page that minted the blobs is still the open document. */
  async _cacheBlobMedia(p, urls) {
    const blobs = [...new Set((urls || []).filter((u) => String(u).startsWith('blob:')))]
      .filter((u) => !this._attachmentCache.has(u)).slice(0, 8)
    if (!blobs.length) return
    try {
      const got = await p.evaluate(async (list) => {
        const out = []
        for (const url of list) {
          try {
            const res = await fetch(url)
            if (!res.ok) continue
            const ab = await res.arrayBuffer()
            if (ab.byteLength > 15 * 1024 * 1024) continue
            const bytes = new Uint8Array(ab)
            let str = ''
            const CH = 0x8000
            for (let i = 0; i < bytes.length; i += CH) str += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
            out.push({ url, mime: res.headers.get('content-type') || 'application/octet-stream', b64: btoa(str), bytes: bytes.length })
          } catch {}
        }
        return out
      }, blobs)
      for (const e of got || []) this._cacheAttachment(e.url, e)
    } catch {}
  }

  async fetchAttachment(url) {
    const u = String(url || '')
    const hit = this._attachmentCache.get(u)
    if (hit) return { ok: true, mime: hit.mime, b64: hit.b64, bytes: hit.bytes, cached: true }
    let ok = u.startsWith('blob:')
    if (!ok) {
      try { const parsed = new URL(u); ok = parsed.protocol === 'https:' && (parsed.hostname === 'muse.ai' || parsed.hostname.endsWith('.muse.ai')) } catch { ok = false }
    }
    if (!ok) throw new Error('attachment URL not allowed')
    if (!u.startsWith('blob:')) {
      // https: context.request shares the profile cookies and never
      // evaluates/navigates on the turn page (consensus isolation).
      const p = await this.requirePage()
      const res = await this.ctx.request.get(u, { timeout: 30000 })
      if (!res.ok()) throw new Error(`attachment fetch failed: ${res.status()}`)
      const buf = await res.body()
      if (buf.length > 15 * 1024 * 1024) throw new Error('attachment fetch failed: 413')
      const entry = {
        mime: res.headers()['content-type'] || 'application/octet-stream',
        b64: buf.toString('base64'), bytes: buf.length,
      }
      this._cacheAttachment(u, entry)
      return { ok: true, ...entry }
    }
    // blob: cache miss — only the minting document can fetch it. Try
    // the current page once; a miss means it navigated away and the
    // caller must re-read the chat (which re-caches at scrape time).
    return this._readSerial(async () => {
      const p = await this.requirePage()
      const r = await p.evaluate(async (url) => {
        try {
          const res = await fetch(url, { credentials: 'include' })
          if (!res.ok) return { ok: false, status: res.status }
          const ab = await res.arrayBuffer()
          if (ab.byteLength > 15 * 1024 * 1024) return { ok: false, status: 413 }
          const bytes = new Uint8Array(ab)
          let str = ''
          const CH = 0x8000
          for (let i = 0; i < bytes.length; i += CH) str += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
          return { ok: true, mime: res.headers.get('content-type') || 'application/octet-stream', b64: btoa(str), bytes: bytes.length }
        } catch (e) { return { ok: false, status: 'blob-expired' } }
      }, u)
      if (!r || !r.ok) throw new Error(`attachment fetch failed: ${(r && r.status) || 'unknown'} (blob no longer live; re-read chat)`)
      this._cacheAttachment(u, r)
      return r
    })
  }

  /** Extract media links (images/videos/attachments) from a chat's messages, optionally downloading. */
  async chatMedia(chat, opts = {}) {
    return this._serial(() => this._chatMedia(chat, opts))
  }

  async _chatMedia(chat, { download = false, dir } = {}) {
    const p = await this.requirePage()
    if (chat !== undefined && chat !== null && chat !== '') await this._openChat(chat)
    else await this.gotoApp()
    const items = await p.locator(SELECTORS.message).evaluateAll((els) =>
      els
        .map((el, index) => {
          const role = el.getAttribute('data-message-role') || ''
          const urls = [...new Set(
            [...el.querySelectorAll('a[href], img[src], video[src], source[src]')]
              .map((n) => n.href || n.currentSrc || n.src || (n.getAttribute && n.getAttribute('src')))
              .filter((u) => u && /^(https?:|blob:)/i.test(u)),
          )]
          const text = (el.innerText || '').replace(/^(You:|User message:|Assistant message:)\s*/i, '').replace(/\s+/g, ' ').trim()
          return { index, role, text: text.slice(0, 120), urls }
        })
        .filter((m) => m.urls.length),
    )
    const all = [...new Set(items.flatMap((m) => m.urls))]
    const result = { items, urls: all, count: all.length, threadUrl: p.url() }
    if (download && all.length) result.downloads = await this._downloadMedia(all, dir)
    return result
  }

  async downloadMedia(urls, dir) {
    return this._serial(() => this._downloadMedia(urls, dir))
  }

  async _downloadMedia(urls, dir) {
    const outDir = dir || path.join(__dirname, 'downloads')
    fs.mkdirSync(outDir, { recursive: true })
    const p = this.page
    const saved = []
    for (const u of urls) {
      try {
        let buf = null
        let mime = ''
        // Prefer fetching inside the page: handles blob: URLs and cookie-authed http.
        if (p && !p.isClosed()) {
          const r = await p.evaluate(async (url) => {
            try {
              const res = await fetch(url)
              const ab = await res.arrayBuffer()
              const bytes = new Uint8Array(ab)
              let s = ''
              const CH = 0x8000
              for (let i = 0; i < bytes.length; i += CH) s += String.fromCharCode.apply(null, bytes.subarray(i, i + CH))
              return { ok: res.ok, status: res.status, mime: res.headers.get('content-type') || '', b64: btoa(s), len: bytes.length }
            } catch (e) { return { ok: false, error: String(e) } }
          }, u)
          if (r && r.ok && r.b64) { buf = Buffer.from(r.b64, 'base64'); mime = r.mime }
          else if (r && r.error) throw new Error(r.error)
        }
        if (!buf) {
          const res = await fetch(u)
          if (!res.ok) throw new Error(`HTTP ${res.status}`)
          buf = Buffer.from(await res.arrayBuffer())
          mime = res.headers.get('content-type') || ''
        }
        const ext = mime.includes('mp4') ? '.mp4' : mime.includes('webm') ? '.webm' : mime.includes('webp') ? '.webp'
          : mime.includes('png') ? '.png' : (mime.includes('jpeg') || mime.includes('jpg')) ? '.jpg' : mime.includes('gif') ? '.gif'
          : mime.includes('pdf') ? '.pdf'
          : mime.includes('csv') ? '.csv'
          : mime.includes('json') ? '.json'
          : mime.includes('markdown') ? '.md'
          : mime.includes('spreadsheetml') ? '.xlsx'
          : mime.includes('wordprocessingml') ? '.docx'
          : mime.includes('presentationml') ? '.pptx'
          : mime.includes('msword') ? '.doc'
          : mime.includes('ms-excel') ? '.xls'
          : mime.includes('ms-powerpoint') ? '.ppt'
          : mime.includes('zip') ? '.zip'
          : mime.includes('xml') ? '.xml'
          : mime.includes('html') ? '.html'
          : (mime.includes('plain') || mime.startsWith('text/')) ? '.txt' : ''
        let name = 'media'
        try { name = decodeURIComponent(new URL(u).pathname.split('/').pop() || 'media') } catch { /* blob: -> uuid */ }
        if (!path.extname(name)) name += ext || '.bin'
        const dest = path.join(outDir, `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}-${name}`)
        fs.writeFileSync(dest, buf)
        saved.push({ url: u.startsWith('blob:') ? 'blob' : u, file: dest, bytes: buf.length, mime })
      } catch (e) {
        saved.push({ url: u.startsWith('blob:') ? 'blob' : u, error: String((e && e.message) || e) })
      }
    }
    return { dir: outDir, saved }
  }

  /** Diagnostic: dump transcript HTML so selectors can be re-verified. */
  async dumpDom(maxChars = 20000) {
    return this._serial(() => this._dumpDom(maxChars))
  }

  async _dumpDom(maxChars = 20000) {
    const p = await this.requirePage()
    await this.gotoApp()
    const info = await p.evaluate((sels) => {
      const pick = (s) => document.querySelector(s)
      const log = pick('[role="log"]')
      const first = pick('[data-message-item]')
      const container = log || (first && first.parentElement) || document.body
      return {
        url: location.href,
        title: document.title,
        counts: {
          messages: document.querySelectorAll(sels.message).length,
          assistant: document.querySelectorAll(sels.assistant).length,
          user: document.querySelectorAll(sels.user).length,
          editor: document.querySelectorAll(sels.editor).length,
        },
        hasApproval: !!document.querySelector(sels.approvalStack),
        html: container.outerHTML,
      }
    }, SELECTORS)
    return { ...info, html: (info.html || '').slice(0, maxChars) }
  }

  async close() {
    if (this.browser) {
      // CDP-attached: disconnect only, never kill the user's browser.
      await this.browser.close().catch(() => {})
      this.browser = null
      this.ctx = null
      this.page = null
      this._resetTurnState()
      return { ok: true, disconnected: true }
    }
    if (this.ctx) {
      await this.ctx.close().catch(() => {})
      this.ctx = null
      this.page = null
    }
    this._pageCrashed = false
    this._resetTurnState()
    return { ok: true }
  }

  /** Clear per-thread turn state after a close: a stale _pending makes the
   *  next waitForReply resume a dead turn, and a stale delta count or
   *  digest set mis-attributes the next thread's messages. */
  _resetTurnState() {
    this._pending = null
    this._lastDeltaCount = 0
    // NOTE: _sentPromptDigests is deliberately NOT cleared here.
    // 2026-11-30 (Quinn, 16:22 UTC): the idle close at 16:33 wiped the
    // digests, so when the reply to the 16:22 prompt rendered at 16:35
    // the relay attributed it browser-origin and skipped it — the real
    // answer was lost. Digests are cleared on thread change instead
    // (_newChat/_openChat); the 500-entry cap bounds the set.
  }
}

export const driver = new MuseDriver()
export default driver
