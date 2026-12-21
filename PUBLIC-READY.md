# Public-ready checklist

No finished/public-ready claim until every row is PROVEN with live
evidence. Status key: PROVEN / UNPROVEN (built, missing named proof) /
BLOCKED (documented product limitation, workaround shipped).

| Bar item | Status | Evidence / exact missing proof |
|---|---|---|
| All suites green | PROVEN | JS + Python suites green locally; CI green on GitHub (verify per HEAD) |
| Duplicate/lost-message drills | PROVEN (drills) | Relay singleton, digest dedup, outbox echo, offset drills; duplicate check 0 across bots, 24h |
| Forced-wedge recovery drill | PROVEN | Shim SIGKILL recovered unattended; independent verifier PASS |
| Rollback proven | PROVEN | Canary rollback drill: restore, restart, verify, re-deploy |
| Secret/PII scan clean | PROVEN (process) | Scan of added lines before every push |
| Stranger-runnable docs/code | PROVEN (mostly) | README bring-up, ENVIRONMENT.md complete, systemd templates, env tool; fresh-clone CI |
| Chat isolation | UNPROVEN live | Dedicated thread per Telegram chat + drills; missing: real DM landing in its own thread on a phone |
| Honest typing | UNPROVEN live | Drills (wedged/queued); missing: phone observation during real turn |
| Ack latency <= ~1s | UNPROVEN | One sample 0.55s; missing: valid `ack_sent` samples, p95 idle+busy |
| Warm reply latency | UNPROVEN | Cold sample 23.4s ack->reply; missing: warm-standby real DM timing |
| Streaming bubbles | UNPROVEN live | Env-gated, drills + leak-free synthetic harness; missing: real long reply on phone |
| Mini App switch/scroll/notify | UNPROVEN | Cache/scroll/notify shipped; missing: phone switch timing, scroll anchor, exactly-one notification |
| Approvals end-to-end | UNPROVEN | Idempotency drills + mid-turn surfacing; missing: real approval decided from phone |
| Secure Store phone flow | UNPROVEN | Atomic claim drills; missing: entry from phone |
| Voice round-trip | UNPROVEN | Synthetic STT perfect; missing: authenticated phone voice note |
| Browser-watch | PARTIAL | `/stop` live; activity status/link built; missing: live browser-tool turn; screenshot intentionally not built (privacy) |
| Fleet rollout verified live | UNPROVEN | Canary only; missing: phone proof, then one-by-one roll with env tool + health gates |
| 24h soak clean | UNPROVEN | Criteria + verdict script ready; missing: roll + 24h clean watchdog/intake/duplicate/ack evidence per bot |
| Read-only side chats | BLOCKED | No rename/read-only/badge API in shim/native path; dedicated thread shipped instead |
| Native intake isolation | BLOCKED | Native turns land in main session; gated off until a routing hook exists |
| Unique TTS speed | UNPROVEN | Repeat clips cached; unique clips server-bound; product decision pending |

Gate order: phone proof -> fleet roll one bot at a time -> 24h soak
per bot -> version bump to 0.2.0 and release notes finalized.
