#!/usr/bin/env node
/**
 * muse-server.mjs
 * ------------------------------------------------------------------
 * MCP (stdio) server exposing Meta Muse (muse.ai) as tools, by driving
 * the real logged-in Chrome via playwright-core. See muse-driver.mjs for
 * the protocol rationale (Muse chat = encrypted "noise" WebSocket).
 *
 * Tools:
 *   muse_status    - browser / login / composer state
 *   muse_login     - open muse.ai and wait for Meta sign-in to complete
 *   muse_new_chat  - start a fresh thread
 *   muse_chat      - send a prompt, wait for the reply, return text
 *   muse_read_last - read the latest assistant message
 *   muse_dump_dom  - diagnostics: transcript HTML + element counts
 *   muse_close     - close the browser
 *   fleet_usage    - per-agent Muse usage + freshness (read-only,
 *                    FLEET_USAGE_FILE points at the collector output)
 *
 * Config (env):
 *   MUSE_PROFILE_DIR   dedicated Chrome profile (default: ./.muse-profile)
 *   MUSE_URL           app URL (default https://muse.ai/)
 *   MUSE_HEADLESS=1    run headless (login must be done beforehand)
 *   MUSE_CHANNEL       chrome | msedge   (default chrome)
 * ------------------------------------------------------------------
 */
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import { z } from 'zod'
import { driver } from './muse-driver.mjs'
import { startShim } from './muse-openai-shim.mjs'
import { readFleetUsage } from './fleet-usage.mjs'

const log = (...a) => console.error('[muse-mcp]', ...a)
const asText = (obj) => ({ content: [{ type: 'text', text: JSON.stringify(obj, null, 2) }] })
const wrap = (fn) => async (args) => {
  try {
    return asText(await fn(args || {}))
  } catch (err) {
    log('tool error:', err && err.message)
    return { isError: true, content: [{ type: 'text', text: `Muse error: ${err && err.message ? err.message : String(err)}` }] }
  }
}

export function buildServer() {
  const server = new McpServer({ name: 'muse', version: '0.1.0' })

  server.registerTool(
    'muse_status',
    {
      title: 'Muse status',
      description: 'Report whether the Muse browser is running, whether you are logged in to muse.ai, and whether the chat composer is ready.',
      inputSchema: {},
    },
    wrap(async () => driver.status()),
  )

  server.registerTool(
    'fleet_usage',
    {
      title: 'Fleet usage',
      description: 'Current Muse usage for every agent (or one named agent): weekly % used, weekly reset, additional % used/left, fetched_at, and status ok/stale/missing/error with a stale flag (older than 2h). Read-only, no secrets. Use before routing work by headroom.',
      inputSchema: {
        agent: z.string().optional().describe('One agent name; omit for all agents.'),
      },
    },
    wrap(async ({ agent }) => readFleetUsage(agent)),
  )

  server.registerTool(
    'muse_login',
    {
      title: 'Muse login',
      description: 'Open muse.ai in the dedicated Chrome window and wait for Meta sign-in to complete. Use when muse_status reports loggedIn=false.',
      inputSchema: {
        timeout_sec: z.number().int().positive().max(900).optional().describe('How long to wait for login (default 300).'),
      },
    },
    wrap(async ({ timeout_sec }) => driver.login((timeout_sec || 300) * 1000)),
  )

  server.registerTool(
    'muse_new_chat',
    {
      title: 'Muse new chat',
      description: 'Start a fresh Muse thread (navigates to the home composer).',
      inputSchema: {},
    },
    wrap(async () => driver.newChat()),
  )

  server.registerTool(
    'muse_chat',
    {
      title: 'Chat with Muse',
      description: 'Send a prompt to Muse and return the assistant reply once streaming finishes. Uses your own logged-in session and token quota.',
      inputSchema: {
        prompt: z.string().optional().describe('The message to send. May be empty when attaching files.'),
        timeout_sec: z.number().int().positive().max(1800).optional().describe('Max seconds to wait for the reply (default 240).'),
        new_thread: z.boolean().optional().describe('Start a new thread before sending (default false = continue current thread).'),
        files: z.array(z.string()).optional().describe('Absolute paths or URLs of images/videos/files to attach to the message.'),
        chat: z.union([z.string(), z.number()]).optional().describe('Target chat by title, index, thread URL, or thread id (default: main chat).'),
      },
    },
    wrap(async ({ prompt, timeout_sec, new_thread, files, chat }) =>
      driver.chat(prompt || '', { timeoutMs: (timeout_sec || 240) * 1000, newThread: !!new_thread, files, chat }),
    ),
  )

  server.registerTool(
    'muse_read_last',
    {
      title: 'Read last Muse reply',
      description: 'Return the most recent assistant message from the current thread without sending anything.',
      inputSchema: {},
    },
    wrap(async () => driver.readLast()),
  )

  server.registerTool(
    'muse_chats',
    {
      title: 'List Muse chats',
      description: 'List the chats in the Muse sidebar (Main chat, Channels, Side chats) with an active flag. Optionally filter by title.',
      inputSchema: {
        query: z.string().optional().describe('Optional case-insensitive title filter.'),
      },
    },
    wrap(async ({ query }) => driver.listChats(query)),
  )

  server.registerTool(
    'muse_open_chat',
    {
      title: 'Open Muse chat',
      description: 'Open a specific Muse chat so later reads/sends target it (instead of the main chat).',
      inputSchema: {
        target: z.union([z.string(), z.number()]).describe('Chat title (substring), index from muse_chats, a thread URL, or a thread id.'),
      },
    },
    wrap(async ({ target }) => driver.openChat(target)),
  )

  server.registerTool(
    'muse_read_chat',
    {
      title: 'Read Muse chat',
      description: 'Return the messages of a chat (all roles) without sending anything. Optionally open a chat first.',
      inputSchema: {
        chat: z.union([z.string(), z.number()]).optional().describe('Optional chat to open first (title, index, URL, or id).'),
        max: z.number().int().positive().max(500).optional().describe('Max messages to return from the end (default 100).'),
      },
    },
    wrap(async ({ chat, max }) => {
      if (chat !== undefined && chat !== null && chat !== '') await driver.openChat(chat)
      return driver.readChat(max || 100)
    }),
  )

  server.registerTool(
    'muse_media',
    {
      title: 'Muse chat media',
      description: 'Extract image/video/attachment links from a chat (Muse replies with share links for generated media). Optionally download them.',
      inputSchema: {
        chat: z.union([z.string(), z.number()]).optional().describe('Chat to open first (title, index, URL, or id).'),
        download: z.boolean().optional().describe('Download the media to disk (default false).'),
        dir: z.string().optional().describe('Directory for downloads (default: ./downloads next to the server).'),
      },
    },
    wrap(async ({ chat, download, dir }) => driver.chatMedia(chat, { download: !!download, dir })),
  )

  server.registerTool(
    'muse_generate_speech',
    {
      title: 'Generate Muse voice clip',
      description: 'Generate a voice clip with Muse\'s own voice tool (text-to-speech) and save it as an MP3 on disk. Uses Muse\'s voice catalog (1,202 voices); see muse_list_voices to search it. The clip is generated in a new thread so it does not pollute the current conversation.',
      inputSchema: {
        text: z.string().min(1).describe('The script to speak, word for word. Written as spoken (numbers/dates in words, no links/emoji/markdown — the driver cleans those).'),
        voice: z.string().optional().describe('Voice name from the catalog (default Helio).'),
        speed: z.number().int().min(1).max(200).optional().describe('Voice speed 1-200, 100 is normal (default 100).'),
        timeout_sec: z.number().int().positive().max(600).optional().describe('Max seconds to wait for the clip (default 180).'),
      },
    },
    wrap(async ({ text, voice, speed, timeout_sec }) =>
      driver.generateSpeech(text, { voice, speed, timeoutMs: (timeout_sec || 180) * 1000 }),
    ),
  )

  server.registerTool(
    'muse_list_voices',
    {
      title: 'List Muse voices',
      description: 'Search Muse\'s text-to-speech voice catalog (1,202 voices, 35 accents) by text, gender, accent, or tone. Use to pick a voice name for muse_generate_speech.',
      inputSchema: {
        text: z.string().optional().describe('Search words; every word must appear in the name, accent, tone, or description.'),
        gender: z.string().optional().describe('female/F, male/M, or neutral/N.'),
        accent: z.string().optional().describe('Accent substring, e.g. "british".'),
        tone: z.string().optional().describe('Tone substring, e.g. "warm".'),
        limit: z.number().int().positive().max(200).optional().describe('Max voices to return (default 20).'),
      },
    },
    wrap(async ({ text, gender, accent, tone, limit }) =>
      driver.listVoices({ text, gender, accent, tone, limit }),
    ),
  )

  server.registerTool(
    'muse_generate_image',
    {
      title: 'Generate Muse image',
      description: 'Generate an image with Muse\'s image tool and save it to disk (.png/.jpg/.webp). Muse has no size, style, seed, or negative-prompt setting: ratio, style, and exclusions are words in the prompt. Takes about a minute. The image is generated in a new thread so it does not pollute the current conversation.',
      inputSchema: {
        prompt: z.string().min(1).describe('The image description. Include ratio, style, and anything to exclude as words in the prompt.'),
        timeout_sec: z.number().int().positive().max(600).optional().describe('Max seconds to wait for the image (default 180).'),
      },
    },
    wrap(async ({ prompt, timeout_sec }) =>
      driver.generateImage(prompt, { timeoutMs: (timeout_sec || 180) * 1000 }),
    ),
  )

  server.registerTool(
    'muse_generate_video',
    {
      title: 'Generate Muse video (experimental)',
      description: 'EXPERIMENTAL: generate a short video (about 10 seconds, one clip) with Muse\'s video tool and save it to disk (.mp4/.webm). Disabled unless MUSE_ENABLE_VIDEO=1 is set. Muse blocks AI video for some accounts/regions and may substitute an animated still, so read the reply. Can take several minutes.',
      inputSchema: {
        prompt: z.string().min(1).describe('The video description. One shot, one action, one camera move per clip; no on-screen text you need to read. Ratio and style are prompt words.'),
        timeout_sec: z.number().int().positive().max(900).optional().describe('Max seconds to wait for the video (default 300).'),
      },
    },
    wrap(async ({ prompt, timeout_sec }) =>
      driver.generateVideo(prompt, { timeoutMs: (timeout_sec || 300) * 1000 }),
    ),
  )

  server.registerTool(
    'muse_send',
    {
      title: 'Send to Muse (no wait)',
      description: 'Send a prompt to Muse WITHOUT waiting for the reply. Returns immediately once the message has left the composer. Pair with muse_wait to wait for the answer, or muse_get_approval to check whether Muse is asking for permission mid-reply.',
      inputSchema: {
        prompt: z.string().optional().describe('The message to send. May be empty when attaching files.'),
        new_thread: z.boolean().optional().describe('Start a new thread before sending (default false = continue current thread).'),
        files: z.array(z.string()).optional().describe('Absolute paths or URLs of images/videos/files to attach to the message.'),
        chat: z.union([z.string(), z.number()]).optional().describe('Target chat by title, index, thread URL, or thread id (default: main chat).'),
      },
    },
    wrap(async ({ prompt, new_thread, files, chat }) =>
      driver.send(prompt || '', { newThread: !!new_thread, files, chat }),
    ),
  )

  server.registerTool(
    'muse_wait',
    {
      title: 'Wait for Muse reply',
      description: 'Wait for the reply to the most recent muse_send to finish streaming. Returns the reply text, messages, and whether Muse is waiting for an approval decision.',
      inputSchema: {
        timeout_sec: z.number().int().positive().max(1800).optional().describe('Max seconds to wait for the reply (default 240).'),
      },
    },
    wrap(async ({ timeout_sec }) =>
      driver.waitForReply({ timeoutMs: (timeout_sec || 240) * 1000 }),
    ),
  )

  server.registerTool(
    'muse_read',
    {
      title: 'Read new Muse messages (delta)',
      description: 'Return only the assistant messages that arrived since the last read (delta read). A full muse_read_chat resets the baseline.',
      inputSchema: {},
    },
    wrap(async () => driver.readDelta()),
  )

  server.registerTool(
    'muse_get_approval',
    {
      title: 'Get pending Muse approval',
      description: 'Return the text of the approval card Muse is waiting on (e.g. "may I send this message?"), or null when Muse is not waiting for a decision. Use before muse_decide_approval.',
      inputSchema: {},
    },
    wrap(async () => driver.getApproval()),
  )

  server.registerTool(
    'muse_get_approval_details',
    {
      title: 'Get full pending Muse approval content',
      description: 'Return the FULL approval content (title + full request text + button labels), including what hides behind the Review gateway on grouped cards ("25 tasks need review"). The probe clicks Review to read the revealed dialog, then best-effort closes it; it never clicks a decision button. Cache the result per approval text instead of calling it on every poll.',
      inputSchema: {},
    },
    wrap(async () => driver.getApprovalDetails()),
  )

  server.registerTool(
    'muse_decide_approval',
    {
      title: 'Decide Muse approval',
      description: 'Approve or deny the pending approval card. This is the owner\'s decision: only call it after the owner has told you which to choose for this specific approval. Fails loudly (no guessing) when there is no card or no matching button.',
      inputSchema: {
        approve: z.boolean().describe('true to approve, false to deny.'),
      },
    },
    wrap(async ({ approve }) => driver.decideApproval(!!approve)),
  )

  server.registerTool(
    'fill_secure_store',
    {
      title: 'Fill Muse Secure Store',
      description: 'Add a credential (site URL, username, password) to Muse\'s Secure Store via Settings -> Secure store -> Add. Verifies the new entry appears in the store list. Only call with credentials the owner has explicitly provided for this site; never invent credentials.',
      inputSchema: {
        site: z.string().min(1).describe('Site URL, e.g. https://example.com.'),
        username: z.string().min(1).describe('Username for the site.'),
        password: z.string().min(1).describe('Password for the site.'),
      },
    },
    wrap(async ({ site, username, password }) => {
      // fillSecureStore returns { ok, site, username, threadUrl }; strip
      // everything but ok/site so no username (and no URL) leaks into
      // MCP results or logs. Never log site/username/password here.
      const r = await driver.fillSecureStore({ site, username, password })
      return { ok: true, site: r.site }
    }),
  )

  server.registerTool(
    'muse_dump_dom',
    {
      title: 'Dump Muse DOM',
      description: 'Diagnostics: element counts and transcript HTML. Use if selectors stop matching after a Muse update.',
      inputSchema: {
        max_chars: z.number().int().positive().max(200000).optional().describe('Truncate HTML to this many characters (default 20000).'),
      },
    },
    wrap(async ({ max_chars }) => driver.dumpDom(max_chars || 20000)),
  )

  server.registerTool(
    'muse_close',
    {
      title: 'Close Muse browser',
      description: 'Close the dedicated Chrome window and release the profile.',
      inputSchema: {},
    },
    wrap(async () => driver.close()),
  )

  return server
}

async function main() {
  const args = process.argv.slice(2)

  if (args.includes('--self-test')) {
    await driver.launch()
    const st = await driver.status()
    log('self-test status:', JSON.stringify(st))
    await driver.close()
    process.exit(0)
  }

  if (args.includes('--dump-dom')) {
    const d = await driver.dumpDom(4000)
    console.error(JSON.stringify({ url: d.url, counts: d.counts, hasApproval: d.hasApproval }, null, 2))
    await driver.close()
    process.exit(0)
  }

  // Optional OpenAI-compatible HTTP shim, sharing this same driver/browser.
  // Default port 8787; disable with MUSE_SHIM_PORT=0.
  const shimPort = process.env.MUSE_SHIM_PORT === undefined ? 8787 : Number(process.env.MUSE_SHIM_PORT)
  const startShimIfEnabled = () => { if (shimPort > 0) startShim({ port: shimPort }) }

  if (args.includes('--serve-only')) {
    startShimIfEnabled()
    return // keep the process alive on the HTTP listener only
  }

  const server = buildServer()
  const transport = new StdioServerTransport()
  await server.connect(transport)
  log('muse MCP server ready on stdio')
  startShimIfEnabled()

  const shutdown = async () => {
    await driver.close().catch(() => {})
    process.exit(0)
  }
  process.on('SIGINT', shutdown)
  process.on('SIGTERM', shutdown)
  process.stdin.on('close', shutdown)
}

main().catch((err) => {
  log('fatal:', err)
  process.exit(1)
})
