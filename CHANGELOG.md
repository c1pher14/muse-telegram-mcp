# Changelog

All notable changes to this project are documented here.
Format follows Keep a Changelog; versioning is SemVer (pre-1.0: minor
bumps may include breaking configuration changes).

## [Unreleased]

Version decision: the package stays at `0.1.0` while this section is
unreleased. It becomes `0.2.0` only when every item in
[PUBLIC-READY.md](PUBLIC-READY.md) is proven; tagging earlier would
claim a reliability bar that live evidence has not met yet.

### Added
- Per-Telegram-chat dedicated Muse thread isolation: every DM, group,
  supergroup topic, and channel routes to its own thread, never the
  ambient/main chat; rename/leave/delete handling; approvals and
  Secure Store prompts route to the originating chat only.
- Streaming partial bubbles in Telegram (env-gated, default off):
  stable-prefix holdback, rate-limited edits, exactly-once final.
- `/stop` and `/cancel` commands that stop a running turn.
- Activity status message on long private-chat turns (sanitized,
  edited in place, deleted on exit) with an Open-in-Muse link.
- Mid-turn approval surfacing with single-shot dedupe.
- Env generation/validation tool (`deploy/gen_bot_env.py`): identity
  preservation, shared-key allowlist, schema validation, atomic write
  with backup, keys-only dry-run diff.
- systemd unit templates and Mini App host/HTTPS setup docs.
- Documentation for all environment variables (`ENVIRONMENT.md`).
- CI workflow (Node + Python suites) and `package-lock.json`.

### Changed
- Honest typing: typing indicator only while a turn is actually
  working; instant silent receipt ack; queued/wedged turns never type.
- Mini App chat switching: stale-while-revalidate server cache, gzip,
  stale-paint with background reconcile, prefetch only when idle.
- Mini App notifications: one loud ping per turn, suppressed while
  visibly watching, retry only after confirmed Telegram failure.
- Voice/media turns run off the poll loop with per-chat FIFO ordering;
  other chats no longer stall behind a voice note.
- Browser pre-warm at shim start; warm standby prevents idle-close
  cold starts (pre-warm measured 28.4s -> 2.26s).
- Approval decide is idempotent (claim by key and signature, replay
  of stored result); Secure Store submit uses an atomic claim.
- Ack/reply timing instrumentation measures user-visible truth
  (`ack_sent`/`reply_sent` only after Telegram accepts).

### Fixed
- Duplicate replies minutes later: untrusted-baseline singleton relay
  leak, digest dedup, count-based outbox echo and DOM dedupe.
- Mini App scroll jump on new messages; cache deletion at 30 minutes.
- Mini App speech-to-text crash and per-request model reload.
- Daemon now loads the `.env` file the README told operators to create.
- Bot registry silently falling back when `BOTS_JSON` was quoted.

### Known limitations
- True WhatsApp-style read-only side chats are not achievable through
  the browser-shim/native paths today (no rename/read-only/badge API);
  dedicated writable thread per Telegram chat is the shipped behavior.
- Native intake is gated off for Telegram turns: it lands in the main
  session, which violates chat isolation.
- Unique text-to-speech clips are slow (server generation bound);
  repeat clips are cached.
- Screenshot browser-watch is intentionally not built: a viewport
  capture can contain other chats/secrets and bypasses text redaction.
