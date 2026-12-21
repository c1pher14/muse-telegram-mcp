#!/usr/bin/env python3
"""Generate/validate a per-bot env file from a template env file.

Fleet-roll safety tool. A daemon whose env lacks MCP_DIR fatal-exits at
start, and stale pilot keys (NATIVE_*) must not silently survive a roll,
so env generation is a validated, dry-run-first step, never a hand edit
right before a restart.

Merge model (explicit classification, no allowlist-by-accident):
  - IDENTITY keys: preserved from the target; a target missing one is a
    hard refusal (never fall through to the template's identity).
  - SHARED keys: taken from the template (allowlist below). A template
    key outside both lists is refused, so a stray per-bot value in the
    template cannot broadcast to every bot.
  - NATIVE_* keys: stripped unless --allow-native (native intake is
    gated off for chat isolation; see ENVIRONMENT.md).
  - Any other target key is preserved as-is and reported.

Output discipline: dry-run (default) prints a keys-only diff with a
short value hash per changed key. Values are never printed, so secrets
cannot leak into logs or reports. --write does an atomic replace of the
resolved real path (symlinks followed), preserving owner/mode, with a
timestamped backup written first and fsync of file + directory.

Emitted syntax is systemd EnvironmentFile syntax (double-quoted,
escaped), and the result is round-trip re-parsed with systemd rules and
asserted equal to the intended map before anything is written.

Usage:
  gen_bot_env.py --kind daemon --template canary.env --target bot.env
  gen_bot_env.py --kind shim   --template canary.env --target bot.env --write
  gen_bot_env.py --kind daemon --template t.env --target b.env \
      --set TG_STREAM_BUBBLES=1
Exit codes: 0 ok, 2 validation/merge refusal, 3 usage/IO error.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from urllib.parse import urlparse

# Per-bot identity: must exist in target, never copied from template.
IDENTITY = {
    "daemon": {"BOT_USERNAME", "BOT_ALIASES", "BOT_SLUG", "OWNER_ID",
               "MUSE_SHIM_URL", "STATE_FILE", "STATUS_FILE",
               "TELEGRAM_BOT_TOKEN"},
    "shim": {"MUSE_SHIM_PORT", "MUSE_PROFILE_DIR"},
}
# Shared fleet configuration: copied from template when present there.
SHARED = {
    "daemon": {"MCP_DIR", "BOTS_JSON", "BOTS_JSON_FILE",
               "MINIAPP_BASE_URL", "TG_MCP_BASE_URL", "MUSE_IDLE_TIMEOUT",
               "SPEAK_SCRIPT", "SPEAK_TIMEOUT", "VOICE_MAX_CHARS",
               "WHISPER_MODEL", "TG_SESSION_TOKEN_DIR", "TG_SECURE_DIR",
               "TG_STREAM_BUBBLES", "TG_STREAM_MIN_S",
               "TG_STREAM_MIN_CHARS", "TG_STREAM_EDIT_INTERVAL_S",
               "TG_STREAM_BURST_S", "TG_STREAM_ACTIVE_CHECK",
               "TG_ACTIVITY_STATUS", "WEBAPP_APPROVE_SCRIPT",
               "POLL_TIMEOUT", "DM_BATCH_MAX", "TIMING_FILE"},
    "shim": {"MUSE_PREWARM", "MUSE_IDLE_TIMEOUT", "MUSE_SHIM_HOST",
             "MUSE_HEADLESS", "MUSE_EXECUTABLE_PATH", "CHROME_PATH"},
}
# Must be present (non-empty) after merge or the roll aborts pre-restart.
REQUIRED = {
    "daemon": {"BOT_USERNAME", "OWNER_ID", "MUSE_SHIM_URL", "MCP_DIR"},
    "shim": {"MUSE_SHIM_PORT", "MUSE_PROFILE_DIR"},
}
# Fill from template only when the target lacks them: a per-bot value
# (e.g. a different Chrome executable) must not be overwritten.
PRESERVE_IF_PRESENT = {"MUSE_EXECUTABLE_PATH", "CHROME_PATH",
                       "SPEAK_SCRIPT"}
BOOL_KEYS = {"TG_STREAM_BUBBLES", "TG_STREAM_ACTIVE_CHECK",
             "TG_ACTIVITY_STATUS", "MUSE_PREWARM", "MUSE_HEADLESS"}
NUMERIC_KEYS = {"MUSE_IDLE_TIMEOUT", "POLL_TIMEOUT", "DM_BATCH_MAX",
                "SPEAK_TIMEOUT", "VOICE_MAX_CHARS", "TG_STREAM_MIN_S",
                "TG_STREAM_MIN_CHARS", "TG_STREAM_EDIT_INTERVAL_S",
                "TG_STREAM_BURST_S", "MUSE_SHIM_PORT"}
MCP_MODULES = ("shim_decide.py", "bots_registry.py")

KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class Refusal(Exception):
    pass


def parse_env(text, source):
    """Parse systemd EnvironmentFile syntax. Duplicate keys abort:
    systemd takes the last assignment, a naive parser the first, and
    merging on a guess is how a daemon runs a different value than the
    one that was reviewed."""
    out = {}
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            raise Refusal(f"{source}:{lineno}: 'export' is not valid "
                          "systemd EnvironmentFile syntax")
        if "=" not in line:
            raise Refusal(f"{source}:{lineno}: no '=' in line")
        key, _, value = line.partition("=")
        key = key.strip()
        if not KEY_RE.match(key):
            raise Refusal(f"{source}:{lineno}: invalid key {key!r}")
        if key in out:
            raise Refusal(f"{source}:{lineno}: duplicate key {key}")
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        out[key] = value
    return out


def render_env(env):
    lines = []
    for key in sorted(env):
        value = env[key].replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key}="{value}"')
    return "\n".join(lines) + "\n"


def value_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()[:8]


def merge(kind, template, target, overrides, allow_native):
    identity, shared = IDENTITY[kind], SHARED[kind]
    stray = set(template) - identity - shared
    stray = {k for k in stray if not k.startswith("NATIVE_")}
    if stray:
        raise Refusal("template keys outside identity/shared allowlist "
                      f"(refusing to broadcast): {sorted(stray)}")
    missing_identity = {k for k in identity
                        if k in REQUIRED[kind] and not target.get(k)}
    if missing_identity:
        raise Refusal("target missing identity keys "
                      f"{sorted(missing_identity)}; refusing to fall "
                      "through to template identity")
    merged = dict(target)
    for key in shared:
        if key in template and not (
                key in PRESERVE_IF_PRESENT and merged.get(key)):
            merged[key] = template[key]
    # Normalize shell-style single-quoted JSON: systemd keeps the
    # quotes literally, so BOTS_JSON='{...}' never parses in the
    # daemon. Emit it unquoted (render_env adds systemd quoting).
    bots_json = merged.get("BOTS_JSON", "").strip()
    if len(bots_json) >= 2 and bots_json[0] == bots_json[-1] == "'":
        try:
            json.loads(bots_json[1:-1])
            merged["BOTS_JSON"] = bots_json[1:-1]
        except ValueError:
            pass  # validation below refuses it loudly
    for key, value in overrides.items():
        if key in identity:
            raise Refusal(f"--set may not override identity key {key}")
        merged[key] = value
    if not allow_native:
        for key in [k for k in merged if k.startswith("NATIVE_")]:
            del merged[key]
    return merged


def validate(kind, env):
    problems = []
    for key in sorted(REQUIRED[kind]):
        if not env.get(key):
            problems.append(f"required key {key} missing/empty")
    mcp_dir = env.get("MCP_DIR")
    if mcp_dir:
        if not os.path.isdir(mcp_dir):
            problems.append("MCP_DIR does not exist or is not a directory")
        else:
            for mod in MCP_MODULES:
                if not os.path.isfile(os.path.join(mcp_dir, mod)):
                    problems.append(f"MCP_DIR lacks {mod}")
    miniapp = env.get("MINIAPP_BASE_URL")
    if miniapp and urlparse(miniapp).scheme != "https":
        problems.append("MINIAPP_BASE_URL must be https (Telegram "
                        "rejects non-HTTPS web_app URLs)")
    shim = env.get("MUSE_SHIM_URL")
    if shim and urlparse(shim).hostname not in ("127.0.0.1", "::1",
                                                "localhost"):
        problems.append("MUSE_SHIM_URL must be loopback (shim has no auth)")
    if env.get("BOTS_JSON"):
        try:
            json.loads(env["BOTS_JSON"])
        except ValueError:
            problems.append("BOTS_JSON is not valid JSON")
    for key in BOOL_KEYS & set(env):
        if env[key].lower() not in ("0", "1", "true", "false", "yes",
                                    "no", "on", "off", ""):
            problems.append(f"{key} is not a boolean value")
    for key in NUMERIC_KEYS & set(env):
        if env[key] == "":
            continue
        try:
            float(env[key])
        except ValueError:
            problems.append(f"{key} is not numeric")
    if problems:
        raise Refusal("validation failed: " + "; ".join(problems))


def diff_keys(before, after):
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(k for k in set(before) & set(after)
                     if before[k] != after[k])
    return added, removed, changed


def atomic_write(path, text):
    real = os.path.realpath(path)
    st = os.stat(real) if os.path.exists(real) else None
    backup = None
    if st is not None:
        backup = f"{real}.bak-{time.strftime('%Y%m%d%H%M%S')}"
        with open(real, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        os.chmod(backup, 0o600)
        if os.path.getsize(backup) != st.st_size:
            raise Refusal("backup size mismatch; aborting before write")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real) or ".",
                               prefix=".env-")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        if st is not None:
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass  # same-user runs; owner already correct
        os.replace(tmp, real)
        dir_fd = os.open(os.path.dirname(real) or ".", os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return backup


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kind", choices=("daemon", "shim"), required=True)
    ap.add_argument("--template", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--set", action="append", default=[],
                    metavar="KEY=VALUE", help="explicit override")
    ap.add_argument("--allow-native", action="store_true",
                    help="keep NATIVE_* keys (default: strip)")
    ap.add_argument("--write", action="store_true",
                    help="write merged env (default: dry-run diff only)")
    args = ap.parse_args(argv)

    overrides = {}
    for item in args.set:
        if "=" not in item:
            print(f"bad --set {item!r}", file=sys.stderr)
            return 3
        k, _, v = item.partition("=")
        overrides[k] = v
    try:
        with open(args.template) as fh:
            template = parse_env(fh.read(), args.template)
        with open(args.target) as fh:
            target = parse_env(fh.read(), args.target)
    except OSError as e:
        print(f"IO error: {e}", file=sys.stderr)
        return 3
    except Refusal as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2

    try:
        merged = merge(args.kind, template, target, overrides,
                       args.allow_native)
        validate(args.kind, merged)
        rendered = render_env(merged)
        if parse_env(rendered, "<rendered>") != merged:
            raise Refusal("round-trip parse mismatch; refusing to write")
    except Refusal as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2

    added, removed, changed = diff_keys(target, merged)
    print(f"target {args.target} kind={args.kind}")
    for k in added:
        print(f"  + {k} (sha {value_hash(merged[k])})")
    for k in removed:
        print(f"  - {k}")
    for k in changed:
        print(f"  ~ {k} (sha {value_hash(target[k])} -> "
              f"{value_hash(merged[k])})")
    if not (added or removed or changed):
        print("  (no changes)")
    if args.write:
        try:
            backup = atomic_write(args.target, rendered)
        except (OSError, Refusal) as e:
            print(f"WRITE FAILED: {e}", file=sys.stderr)
            return 3
        print(f"written; backup: {backup}")
    else:
        print("dry-run only; pass --write to apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
