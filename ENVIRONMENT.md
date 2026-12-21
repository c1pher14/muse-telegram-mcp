# Environment variables — complete reference

Generated from the code (`os.environ` / `os.getenv` / `process.env` /
shell `${VAR:-...}` reads in tracked source, tests excluded) and
checked against it: every variable the code reads is in a table below.
103 variables found, 103 documented. If you add a read, add a row.

Conventions: **required** = the process refuses to start or the feature
cannot work without it. "—" as a default means unset/empty disables the
feature. Boolean flags accept `1` / `true` / `yes` / `on`
(case-insensitive) unless a row says otherwise. Secrets
(`TELEGRAM_BOT_TOKEN`, `NATS_PASSWORD`, token files) belong in 0600 env
files, never in the repo. Deployment layout: `deploy/README.md`;
quick-start subset: `.env.example`.

## Shared: bot registry and owner

| Variable | Purpose | Default |
| --- | --- | --- |
| `BOTS_JSON` | Canonical bot registry as inline JSON (schema: `mcp/bots.example.json`; legacy shapes normalized by `mcp/bots_registry.py`). Wins over `BOTS_JSON_FILE`. | — (example bot / empty, per consumer) |
| `BOTS_JSON_FILE` | Path to a JSON file with the same registry. | — |
| `OWNER_ID` | **Required.** Owner's Telegram user id; only this user may use the bot or submit forms. No default anywhere. | — |
| `MCP_DIR` | Directory holding the `mcp/` modules (`shim_decide.py`, `bots_registry.py`, `tg_*.py`) for the daemon, watchdogs, Mini App host, and `watchdog/install.sh` target. | `../mcp` next to the daemon / host; `/opt/muse-mcp` in `install.sh` |
| `SHIM_DECIDE_DIR` | Directory holding `shim_decide.py` (and `bots_registry.py`) for the watchdogs; guarded import, features degrade without it. | — |

## Telegram daemon (one instance per bot)

| Variable | Purpose | Default |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | **Required.** This bot's BotFather token. | — |
| `BOT_USERNAME` | **Required.** Bot username without `@` (group-mention matching). | — |
| `BOT_ALIASES` | Comma-separated short @aliases that also wake the bot in groups. | — |
| `BOT_SLUG` | Registry slug override for this daemon (approval sender identity). | derived from shim port / username |
| `SERVICE_NAME` | Health-status bot name override (`telegram-daemon@<slug>` form accepted). | derived from `STATE_FILE` dir / cwd |
| `MUSE_SHIM_URL` | **Required for the daemon.** Base URL of this bot's own shim, e.g. `http://127.0.0.1:8791/v1`. Also read by `muse-cli.mjs`. | daemon: —; CLI: `http://127.0.0.1:8787/v1` |
| `MINIAPP_BASE_URL` | Public HTTPS Mini App URL ending in `/tg-app`; enables menu button + `web_app` buttons. Telegram rejects non-HTTPS (see `deploy/README.md`). | — (no Mini App buttons) |
| `TG_MCP_BASE_URL` | Base URL of the Mini App host for stream-activity probes. | `MINIAPP_BASE_URL` minus `/tg-app` |
| `POLL_TIMEOUT` | `getUpdates` long-poll timeout, seconds. | `30` |
| `STATE_FILE` | Persisted update offset + chat state. | `state.json` |
| `STATUS_FILE` | Fleet-monitoring status file. | `status.json` |
| `TIMING_FILE` | Per-message timing JSONL. | `timings.jsonl` next to `STATUS_FILE` |
| `DM_BATCH_MAX` | Max consecutive DMs combined into one Muse turn. | `8` |
| `MUSE_IDLE_TIMEOUT` | Seconds of inactivity before the Muse browser idle-closes; `0` = warm standby, never close. | `600` |
| `WHISPER_MODEL` | faster-whisper model for voice notes (daemon + Mini App transcription). | `tiny` |
| `SPEAK_SCRIPT` | Fallback speech helper path. | `speak.mjs` next to the daemon |
| `SPEAK_TIMEOUT` | Seconds to allow for voice generation. | `240` |
| `VOICE_MAX_CHARS` | Max reply characters to speak. | `1500` |
| `WEBAPP_APPROVE_SCRIPT` | Sender script for Web App approval buttons; unset disables them. | — |
| `TG_STREAM_ACTIVE_CHECK` | `0` disables the `/tg-stream-active` idle-close probe (token-recency layer stays). | `1` |
| `TG_RELAY_MAIN_TO_DM` | Mirror main/unmapped-thread deltas into the owner DM. | off |
| `TG_CHANNEL_TURNS` | Let channel posts trigger turns (off by default; bot-authored posts could loop). | off |
| `TG_STREAM_BUBBLES` | Stream partial replies as edited Telegram messages (stable-prefix holdback, monotonic freeze, final overwrite). | off |
| `TG_STREAM_MIN_S` | Minimum turn age before first streamed partial. | `8` |
| `TG_STREAM_MIN_CHARS` | Minimum stable characters before first streamed partial. | `80` |
| `TG_STREAM_EDIT_INTERVAL_S` | Minimum seconds between streamed edits per chat. | `2.5` |
| `TG_STREAM_BURST_S` | Wait-burst seconds once prompt confirmed and streaming. | `2` |

## Native intake pilot (daemon, env-gated, default off)

Only a bot whose env sets `NATIVE_INTAKE=1` loads `telegram/native_intake.py`.

| Variable | Purpose | Default |
| --- | --- | --- |
| `NATIVE_INTAKE` | Enable the native-intake path. | off |
| `NATIVE_TARGET_BOT` | Bot id native tasks are addressed to. | — |
| `NATIVE_ISOLATED` | Isolated native mode. | off |
| `NATIVE_RACE` | Race native vs browser turns (canary only; see next row). | off |
| `NATIVE_RACE_ALLOW_DUPLICATE_EXECUTION` | Required acknowledgement for `NATIVE_RACE`: both turns run with the same tools and can both act. | off |
| `NATIVE_TIMEOUT_S` | Native reply timeout, seconds. | `30` |
| `NATIVE_POLL_S` | Native poll interval, seconds. | `0.5` |
| `NATIVE_INPROCESS_GET` | Fetch native replies in-process. | on |
| `NATIVE_A2A_CLIENT` | A2A client program path. | — |
| `NATIVE_A2A_URL` | A2A server URL. | — |
| `NATIVE_A2A_KEY_FILE` | A2A key file. | — |
| `NATIVE_A2A_SECRET_FILE` | A2A secret file. | — |
| `NATIVE_A2A_TRUST_KEY_FILE` | A2A trust key file. | — |
| `NATIVE_A2A_FROM` | Sender id on native tasks. | `native-intake` |
| `NATIVE_STATE_FILE` | Native intake state file. | — |
| `NATIVE_LOG_FILE` | Native intake log file. | — |

## Shim, driver, and CLI (Node)

| Variable | Purpose | Default |
| --- | --- | --- |
| `MUSE_SHIM_PORT` | Shim listen port; `0` disables the shim in `muse-server.mjs`. | `8787` |
| `MUSE_SHIM_HOST` | Shim listen host. The shim has no auth — keep loopback. | `127.0.0.1` |
| `MUSE_SHIM_TIMEOUT_MS` | Default shim request timeout, ms. | `240000` |
| `MUSE_SHIM_MODELS` | Comma-separated model ids the shim advertises. | `muse-spark-1.3,muse-spark-1.3-contributor,muse` |
| `MUSE_PREWARM` | Launch the browser at shim start so the first turn skips cold-start. | off |
| `MUSE_URL` | Muse app URL the driver drives. | `https://muse.ai/` |
| `MUSE_PROFILE_DIR` | Chrome profile directory holding the Muse login (one per bot). | `./.muse-profile` |
| `MUSE_HEADLESS` | `1` = headless Chrome. | off |
| `MUSE_CHANNEL` | Playwright Chrome channel. | `chrome` |
| `MUSE_EXECUTABLE_PATH` | Chrome executable path for the driver. | — (auto-detect) |
| `CHROME_PATH` | Chrome executable for `telegram/speak.mjs` only (the driver uses `MUSE_EXECUTABLE_PATH`). | — (auto-detect) |
| `CHROME_PROFILE` | Chrome profile for `telegram/speak.mjs` (or `--profile`). | — |
| `MUSE_LAUNCH_TIMEOUT_MS` | Browser launch timeout, ms. | `60000` |
| `MUSE_STREAM_QUIET_MS` | Streaming stability gate: text must be unchanged this long before emitting, ms. | `600` |
| `MUSE_CDP` | Attach to an existing Chrome over CDP at this URL instead of launching (disconnect-only on close). | — |
| `MUSE_ENABLE_VIDEO` | `1` enables video generation tools. | off |
| `MUSE_CLI_AUTOSTART` | `0` stops `muse-cli.mjs` auto-starting a shim when none answers. | on |

## Mini App host and mcp modules

| Variable | Purpose | Default |
| --- | --- | --- |
| `TG_SECURE_DIR` | One-time form tokens, per-bot password/status files, requests, session tokens, always-allow store. Keep `0700`. | `./tg-secure` |
| `TG_SESSION_TOKEN_DIR` | Mini App session-token directory (host, purge tool, daemon idle-close check — set consistently everywhere). | `<TG_SECURE_DIR>/session-tokens` (daemon: —, layer off) |
| `TG_ALWAYS_ALLOW_DIR` | Always-allow approval records. | `<TG_SECURE_DIR>/always-allow` |
| `TG_MINIAPP_DIR` | Static Mini App bundle directory. | `mcp/tg_miniapp/` |
| `TG_DOWNLOADS_DIR` | Files the Mini App hands out for download. | `./downloads` |
| `TG_NOTIFY_ON_DONE` | `0` disables the "reply ready" DM after a Mini App turn. | `1` |
| `BOT_TOKEN_DIR` | Per-bot token files at `<BOT_TOKEN_DIR>/<slug>/token.env`. | `./tokens` |
| `TOKEN_JSON_FILE` | JSON file mapping slug → `{"token": ...}`, for bots whose registry entry sets `token_source: "json"`. | — |
| `LEGACY_BOT` | Slug the legacy global form-token maps to. | first registry bot |
| `FILL_WORKER_BASE_DIR` | Secure-store fill worker base dir override (test seam; normally `TG_SECURE_DIR`). | `TG_SECURE_DIR` |

## Watchdogs

Approval-block watchdog (`watchdog/approval-block-watch.py` + `install.sh`):

| Variable | Purpose | Default |
| --- | --- | --- |
| `OWNER_CHAT_ID` | **Required.** Owner chat the watchdog DMs. | — |
| `BOT_TOKEN_FILE` | File holding the watchdog bot's token; without it the watch probes but cannot DM. Also read by `install.sh` for its report. | — |
| `SEND_APPROVE_SCRIPT` | Approve-button helper; without it DMs go out buttonless. | — |
| `APPROVAL_BLOCK_STATE_FILE` | Throttle state file (0600). | `approval-block-state.json` |
| `WATCH_DIR` | `install.sh` target dir for the watchdog script. | `/opt/approval-block-watch` |
| `APPROVE_SCRIPT` | `install.sh` approve-helper path (report only). | — |

Intake-silence watchdog (`watchdog/intake-silence-watch.py`):

| Variable | Purpose | Default |
| --- | --- | --- |
| `NATS_URL` | **Required.** Task-bus NATS URL. | — |
| `NATS_USER` | NATS auth user. | — |
| `NATS_PASSWORD` | NATS auth password. | — |
| `NATS_CA_FILE` | NATS TLS CA file. | — |
| `NATS_ENV_FILE` | Optional 0600 file holding `NATS_*` settings so units need not inline them. | — |
| `NATS_STREAM` | NATS stream name. | `fleet` |
| `A2A_URL` | **Required.** Task-bus HTTP URL. | — |
| `A2A_CLIENT` | **Required.** A2A client program path. | — |
| `A2A_KEY_FILE` | **Required.** A2A key file. | — |
| `A2A_SECRET_FILE` | **Required.** A2A secret file. | — |
| `A2A_SENDER_ID` | Sender id on watchdog tasks. | `intake-silence-watch` |
| `A2A_NATS_ENABLED` | File listing bot ids on NATS intake (one per line); unlisted bots are push/list intake. | — (membership unknown) |
| `OVERSEER_ID` | Overseer bot id alerts are addressed to. | `overseer` |
| `PUSH_INTAKE_BOTS` | Comma-separated slugs on HTTPS-push intake (NATS signals skipped for them). | — |
| `BOTS_STATUS_DIR` | Per-bot daemon status at `<BOTS_STATUS_DIR>/<slug>/status.json`. | `bots` |
| `INTAKE_SILENCE_STATE_FILE` | Watchdog state file. | `intake-silence-watch.json` |
| `INTAKE_SILENCE_PENDING_DIR` | Pending-alert state directory. | `intake-silence-state` |

## Fleet-usage tools (`tools/fleet-usage/`, `fleet-usage.mjs`)

| Variable | Purpose | Default |
| --- | --- | --- |
| `FLEET_USAGE_AGENTS` | **Required** (collector). Comma-separated agent names. | — |
| `FLEET_USAGE_STATUS_DIR` | Directory holding `<agent>.json` status files. | `muse-status` |
| `FLEET_USAGE_FILE` | Limits file the collector updates and `fleet-usage.mjs` reads. | collector: `limits-live.json`; reader: — (unconfigured) |
| `FLEET_USAGE_FERRY_HOST` | **Required** (publisher). Collector host to ferry status to over SSH. | — |
| `FLEET_USAGE_FERRY_USER` | **Required** (publisher). SSH user on the collector host. | — |
| `FLEET_USAGE_FERRY_DIR` | **Required** (publisher). Collector directory (`muse-status/` under it). | — |
| `FLEET_USAGE_FERRY_KEY` | SSH identity file for the ferry. | — |
| `FLEET_USAGE_FERRY_KNOWN_HOSTS` | SSH known-hosts file for the ferry. | — |

## Manual helpers (`manual/`)

| Variable | Purpose | Default |
| --- | --- | --- |
| `FFMPEG` | ffmpeg binary for `manual/qc-video.mjs`. | `ffmpeg` |
| `FFPROBE` | ffprobe binary for `manual/qc-video.mjs`. | `ffprobe` |
