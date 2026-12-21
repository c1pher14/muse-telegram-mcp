# telegram/

The Telegram daemon that talks to this fork's shim. Runs on your server
as systemd template services (`telegram-daemon@.service`, one instance
per bot), independent of the Muse runtime.

- `telegram-daemon.py` — the daemon (generalized, one instance per
  bot). Polls the Telegram Bot API, sends messages to Muse via that bot's
  own shim, posts replies back. No bot identity is baked in: every
  per-bot value comes from the environment (systemd template units
  `muse-mcp@.service` / `telegram-daemon@.service` + the per-bot env
  files under your install dir, e.g. `<install-dir>/bots/<name>/`).
  Configure the bots it knows about with the canonical registry:
  `BOTS_JSON` inline or `BOTS_JSON_FILE` (schema in
  `mcp/bots.example.json`, normalized by `mcp/bots_registry.py` — the
  same value the mcp modules and watchdogs read; legacy shapes still
  parse). It defaults to a single example bot. Deploy templates:
  `deploy/`. The owner's Telegram user id comes from the
  `OWNER_ID` env var (required, no default). Handles text, voice notes
  (faster-whisper transcription), photos/documents, opt-in voice replies
  (via the fork's `/v1/muse/speech` endpoint, with `speak.mjs` as
  fallback), image generation (`/image`), voice catalog (`/voices`), and
  approval review (`/review`, `/approve`, `/always-allow`, `/deny`). It
  also mirrors the bot's main-chat replies into the owner's DM (the
  delta relay): fresh multi-bubble turns are forwarded whole and in
  order, stale batches after idle-down are dropped, and replies the
  owner typed in the browser are not re-forwarded. Persists the
  getUpdates offset only AFTER the reply is sent, so a restart mid-turn
  re-polls the unanswered update instead of dropping it.
- `speak.mjs` — fallback speech helper (own Chrome, Playwright). Only
  used when the shim's speech endpoint fails. Pass the Chrome profile
  and executable with `--profile` / `--chrome` or the `CHROME_PROFILE` /
  `CHROME_PATH` env vars — no paths are hardcoded.

Deploy: copy the daemon to your install dir (e.g.
`<install-dir>/telegram-daemon/`) on your server, `python3 -m py_compile`
it, and restart the services (`telegram-daemon@<bot>`). The bot token
lives only in the per-bot env file (0600) on your server — never in
this repo.
