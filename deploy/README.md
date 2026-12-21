# Deploying on a server (systemd + Mini App HTTPS)

Everything here uses placeholders — replace `/opt/muse-telegram-mcp`,
the `muse` user, the `example-bot` slug, and `miniapp.example.com`
with your own. No value in this directory is a real host, bot, or path
from anyone's deployment.

## Shape of a deployment

One bot = one shim process (its own Chrome profile + loopback port) +
one Telegram daemon. The Mini App host is shared by all bots. The
watchdogs in `../watchdog/` are optional extras with their own units.

```
/opt/muse-telegram-mcp/            this repo checkout
  bots.json                         canonical registry (from mcp/bots.example.json)
  bots/<slug>/shim.env              per-bot shim settings
  bots/<slug>/daemon.env            per-bot daemon settings (0600, bot token)
  bots/<slug>/chrome-profile/       that bot's Muse login
  bots/<slug>/state.json            daemon offset/chat state (created at runtime)
  tokens/<slug>/token.env           TELEGRAM_BOT_TOKEN=... for the Mini App host (0600)
  tg-secure/                        one-time form tokens + session tokens (0700)
  miniapp.env                       Mini App host settings
```

The registry is the single source of truth: `bots.json` (schema in
`mcp/bots.example.json`, normalization in `mcp/bots_registry.py`) is
read by the daemon, the mcp modules, both watchdogs, and the Mini App
via `BOTS_JSON_FILE` (or inline `BOTS_JSON`). Each bot's `shim_port`
there must match `MUSE_SHIM_PORT` in its `shim.env` and the port in
`MUSE_SHIM_URL` in its `daemon.env`.

## Install

```sh
sudo useradd --system --home /opt/muse-telegram-mcp muse   # or reuse a user
sudo git clone <this-repo> /opt/muse-telegram-mcp
cd /opt/muse-telegram-mcp
npm ci                      # Node deps (playwright-core, MCP SDK)
pip install uvicorn         # Mini App host only
pip install faster-whisper  # daemon voice notes only (optional)
cp mcp/bots.example.json bots.json   # then edit: slug, username, port
mkdir -p bots/example-bot tokens/example-bot tg-secure
chmod 700 tg-secure
cp deploy/systemd/env/shim.env.example   bots/example-bot/shim.env
cp deploy/systemd/env/daemon.env.example bots/example-bot/daemon.env
cp deploy/systemd/env/miniapp.env.example miniapp.env
# Fleet roll / adding a bot to an existing fleet: generate each bot's
# env from a known-good template instead of hand-editing. Dry-run first
# (keys-only diff, values never printed); validation refuses missing
# MCP_DIR, non-https Mini App URLs, non-loopback shim URLs, duplicate
# keys, and strips stale NATIVE_* unless --allow-native:
#   python3 deploy/gen_bot_env.py --kind daemon \
#       --template bots/<canary>/daemon.env --target bots/<slug>/daemon.env
#   python3 deploy/gen_bot_env.py --kind shim \
#       --template bots/<canary>/shim.env --target bots/<slug>/shim.env
# Re-run with --write to apply (atomic, backup first, 0600).
# Fill in every empty value. daemon.env and tokens/<slug>/token.env
# hold the BotFather token: chmod 600 both.
sudo cp deploy/systemd/muse-mcp@.service \
        deploy/systemd/telegram-daemon@.service \
        deploy/systemd/tg-miniapp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now muse-mcp@example-bot
# Log that bot's Chrome profile into Muse once (headful or CDP), then:
sudo systemctl enable --now telegram-daemon@example-bot tg-miniapp
```

Full variable reference: `../ENVIRONMENT.md`.

## Mini App: host + HTTPS (required)

Telegram only opens Mini Apps and `web_app` buttons at **public HTTPS
URLs with a valid certificate**. `http://`, a bare IP address, a
self-signed certificate, and `localhost` are all rejected by Telegram
clients — there is no setting that relaxes this. So the Mini App needs
three pieces:

1. **The host** — `deploy/miniapp_host.py` mounts the `mcp/tg_*.py`
   ASGI handlers (Mini App bundle, stream, panel, approve form, secure
   form) under uvicorn on `127.0.0.1:8443`. Single worker is required:
   the stream registry lives in process memory. If you already run an
   ASGI app, mount the same five handlers there instead and skip this
   file.
2. **The HTTPS reverse proxy** — nginx
   (`deploy/nginx-tg-miniapp.conf.example`) or Caddy
   (`deploy/Caddyfile.example`, automatic certificates) terminates TLS
   on a public hostname and proxies only `/tg-*` to the loopback host.
   SSE (`/tg-stream`) must not be buffered: the examples set
   `proxy_buffering off` / `flush_interval -1` and a long read timeout.
3. **The URL wiring** — set
   `MINIAPP_BASE_URL=https://miniapp.example.com/tg-app`
   (note the `/tg-app` suffix; the daemon appends `?bot=<slug>`) in
   each `daemon.env` and in `miniapp.env`, then restart the daemons.
   The daemon sets the bot's menu button to that URL and adds
   "Open chat" `web_app` buttons. Optionally also set the same URL as
   the bot's menu button / Mini App URL in BotFather
   (`/setmenubutton`), which covers clients that read it from there.

Security boundaries, do not blur them:

- The **shim ports have no auth** and must stay on loopback
  (`MUSE_SHIM_HOST=127.0.0.1`). Never proxy them.
- The Mini App host binds loopback; only the proxy is public, and it
  forwards `/tg-*` only. Every dynamic route still checks Telegram
  `initData` against that bot's token plus the owner id
  (`OWNER_ID`), and forms are one-time-token gated — the proxy is
  transport, not the auth layer.
- Bot tokens live only in `daemon.env` / `tokens/<slug>/token.env`
  (0600), never in `bots.json` or the repo.

## Verify

```sh
systemctl status muse-mcp@example-bot telegram-daemon@example-bot tg-miniapp
curl -s http://127.0.0.1:8791/health                 # shim up + logged in
curl -s http://127.0.0.1:8443/tg-app/bots.json      # registry display names
curl -sI 'https://miniapp.example.com/tg-app?bot=example-bot'   # 200 via proxy
journalctl -u telegram-daemon@example-bot -f         # then DM the bot
```

A `403 unknown bot` from `/tg-app` means the `?bot=` slug is not in
`bots.json`; a menu button that never appears means `MINIAPP_BASE_URL`
is empty, not HTTPS, or missing the `/tg-app` suffix.
