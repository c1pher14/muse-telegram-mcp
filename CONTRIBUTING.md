# Contributing

Thanks for helping! This project automates a real browser, so a few invariants matter.

## Dev setup

```bash
git clone https://github.com/c1pher14/muse-telegram-mcp.git
cd muse-telegram-mcp
npm install
npm run selftest        # log in to Muse once
node muse-cli.mjs "Say hello in three words."
```

## Layout

| File | Role |
| --- | --- |
| `muse-driver.mjs` | Playwright driver: selectors, `_run`/`chat`/`chatStream`, `_serial` queue, persistent launch with CDP fallback; speech, image/video, approval, and send/wait/read methods |
| `muse-server.mjs` | MCP stdio server (22 tools) + starts the shim; `--self-test`, `--dump-dom`, `--serve-only` |
| `muse-openai-shim.mjs` | OpenAI-compatible HTTP shim (SSE, tool parsing, `SHAPE_RULES`) |
| `muse-cli.mjs` | Thin CLI over the shim |
| `telegram/telegram-daemon.py` | Telegram daemon: polls the Bot API, routes messages to the shim, handles `/voice`, `/image`, `/voices`, `/approve`, `/deny`, `/review`, `/always-allow` |
| `mcp/tg_miniapp/` | Telegram Mini App front-end (approvals view) + `mcp/tg_miniapp.py` server |
| `mcp/tg_secure_form.py` | One-time, owner-only secure form for collecting a credential a bot needs |
| `watchdog/` | Approval-block watchdog + intake-silence watch (systemd service + timer) |

## Invariants (please keep these true)

- **Never kill the user's browser.** A CDP-attached session must `disconnect` only on `close()`.
- **One shared thread, serialized.** All browser actions go through `driver._serial`.
- **Streaming stays correct.** Emit only monotonic, stability-quieted text (`STREAM_QUIET_MS`); a mid-message draft rewrite must not duplicate in the append-only SSE stream.
- **Exactly one `finish_reason` chunk** per streamed completion.
- **Tool calling is prompt-injected and decision-only** ("do not execute") — otherwise Muse tries to actually perform the action and hangs.
- **Prompts go out verbatim.** Never wrap a message in `### USER/### ASSISTANT` roleplay markers or a "continue the conversation" wrapper — Muse detects that as prompt-injection and refuses. Attachments are set on the hidden composer `input[type="file"]`.
- **Public-repo standard (see below).** Nothing team-specific in tracked code, ever.


## Public-repo standard

Everything in this repo is written generalized, so it can be pushed to
GitHub as-is and anyone can download it and use it.

- **No team-specific values in tracked code.** No hardcoded IDs, secrets,
  hostnames, absolute paths, or bot/fleet names — placeholders and example
  config only (see `mcp/bots.example.json` and `.env.example`).
- **Local config lives in gitignored files.** Bot tokens, owner IDs, shim
  ports, and host paths go in a local `bots.json` / `.env` (both
  gitignored), never in code. No Chrome profiles, no captures (`*.har`),
  no tokens.
- **Example config is usable as-is.** Copy `mcp/bots.example.json` to
  `bots.json`, fill in your own values, run. A fresh clone must work
  without editing tracked files.
- **Tests use fixtures only.** Test fixtures use the placeholder ID
  `111111111` and `example.invalid` hosts — never real IDs, tokens, or
  hosts.
- **Check before you push.** Grep your diff for IDs, tokens, hostnames,
  absolute paths, and bot names before pushing to a public branch.

## Verify

```bash
npm run selftest                      # browser + login + composer
node muse-cli.mjs "Hi in 3 words."    # end-to-end through the shim
```

For streaming/shape regressions, start `startShim()` on a spare port and assert the
concatenated SSE equals the final reply (no duplicated draft).

## Pull requests

- Keep changes focused; match the surrounding style.
- Add no comments unless they explain non-obvious *why*.
- Describe what you verified (command + observed output).
