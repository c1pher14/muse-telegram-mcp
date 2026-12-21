"""Canonical bot registry: one BOTS_JSON schema for every consumer.

THE schema (see mcp/bots.example.json): a JSON object mapping a bot slug
to an entry object::

    {
      "example-bot": {
        "display_name": "Example Bot",   // human label (Mini App, DMs)
        "username": "examplebot",        // Telegram username, no "@"
        "shim_port": 8791,               // loopback Muse shim port
        "shim_url": "http://127.0.0.1:8791",
        "token_file": "./tokens/example-bot/token.env",
        "token_source": "env"            // "env" (default) or "json"
      }
    }

Only the slug is required; every field is optional and consumers use
what they need. ``shim_port`` and ``shim_url`` are two spellings of the
same fact: give either one and normalization derives the other
(``shim_url`` defaults to ``http://127.0.0.1:<shim_port>``).

Configuration, in priority order:

1. ``BOTS_JSON`` -- the registry as an inline JSON string.
2. ``BOTS_JSON_FILE`` -- path to a JSON file with the same content
   (copy mcp/bots.example.json to bots.json and edit).

Backward-compatible normalization. Older consumers each invented their
own incompatible shape; all of them still parse and are upgraded to the
canonical entry above:

- mcp modules:      {"slug": {"display_name": ..., "shim_port": ...,
                              "token_file": ..., "token_source": ...}}
- telegram daemon:  {"slug": {"display_name": ..., "shim_url": ...,
                              "username": ...}}
- approval watchdog:{"slug": {"port": ..., "name": ...}}
                    ("port" -> shim_port, "name" -> display_name)
- intake watchdog:  ["slug", ...]           (bare list of slugs)
- Mini App bundle:  {"bots": {"slug": {"display_name": ...}}}
                    (the wrapper the /tg-app/bots.json endpoint serves)
- shorthand:        {"slug": "Display Name"} or a list of entry objects
                    carrying their slug in "slug" / "id" / "bot".

Keys starting with "_" (e.g. "_comment" in the example file) are
documentation, never bots. Unknown entry fields are preserved so newer
fields do not break older consumers. Normalized entries also carry the
legacy aliases "name" (= display_name) and, when a port is known,
"port" (= shim_port), so a consumer written against an old shape keeps
working against the canonical registry unchanged.

This module is stdlib-only and single-file copyable (like shim_decide.py):
deployments that copy individual scripts can copy this file next to them.
"""

import json
import os
import urllib.parse

__all__ = ["normalize_bots", "parse_bots_json", "load_bots", "EXAMPLE_BOTS"]

EXAMPLE_BOTS = {
    "example-bot": {
        "display_name": "Example Bot",
        "username": "examplebot",
        "shim_port": 8791,
        "shim_url": "http://127.0.0.1:8791",
    }
}

_TOKEN_SOURCES = ("env", "json")


def _clean_port(value):
    """A valid TCP port as int, or None. Bools and junk are rejected;
    numeric strings (a common env-file accident) are accepted."""
    if isinstance(value, bool):
        return None
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _port_from_url(url):
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        return _clean_port(urllib.parse.urlparse(url.strip()).port)
    except ValueError:
        return None


def _normalize_entry(slug, entry):
    if isinstance(entry, str):
        entry = {"display_name": entry}
    if not isinstance(entry, dict):
        entry = {}
    out = dict(entry)  # preserve unknown fields for forward compat
    out.pop("slug", None)
    out.pop("id", None)
    out.pop("bot", None)

    display = entry.get("display_name") or entry.get("name") or slug
    out["display_name"] = str(display)
    out["name"] = out["display_name"]  # legacy alias (approval watchdog)

    username = entry.get("username")
    if isinstance(username, str) and username.strip():
        out["username"] = username.strip().lstrip("@")
    else:
        out.pop("username", None)

    shim_url = entry.get("shim_url")
    if not (isinstance(shim_url, str) and shim_url.strip()):
        shim_url = None
    port = _clean_port(entry.get("shim_port"))
    if port is None:
        port = _clean_port(entry.get("port"))  # legacy alias
    if port is None and shim_url:
        port = _port_from_url(shim_url)
    if port is not None:
        out["shim_port"] = port
        out["port"] = port  # legacy alias (approval watchdog)
        if not shim_url:
            shim_url = "http://127.0.0.1:%d" % port
    else:
        out.pop("shim_port", None)
        out.pop("port", None)
    if shim_url:
        out["shim_url"] = shim_url.strip()
    else:
        out.pop("shim_url", None)

    token_file = entry.get("token_file")
    if isinstance(token_file, str) and token_file.strip():
        out["token_file"] = token_file.strip()
    else:
        out.pop("token_file", None)
    # Explicit default: consumers branch on == "json", everything else
    # (absent, junk) is the env-file source.
    out["token_source"] = (entry.get("token_source")
                           if entry.get("token_source") in _TOKEN_SOURCES
                           else "env")
    return out


def normalize_bots(data):
    """Any historical BOTS_JSON shape -> {slug: canonical entry}.

    Returns {} for anything unusable (None, numbers, empty containers);
    callers decide their own fallback.
    """
    # Mini App wrapper: {"bots": {...}} with only documentation keys
    # beside it. A registry that genuinely has a bot slugged "bots"
    # alongside other bots is left alone.
    if isinstance(data, dict) and isinstance(data.get("bots"), (dict, list)):
        others = [k for k in data if k != "bots" and not str(k).startswith("_")]
        if not others:
            data = data["bots"]

    items = []
    if isinstance(data, dict):
        items = list(data.items())
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, str):
                items.append((entry, {}))
            elif isinstance(entry, dict):
                slug = entry.get("slug") or entry.get("id") or entry.get("bot")
                if slug:
                    items.append((slug, entry))

    out = {}
    for slug, entry in items:
        if not isinstance(slug, str):
            continue
        slug = slug.strip()
        if not slug or slug.startswith("_"):
            continue
        out[slug] = _normalize_entry(slug, entry)
    return out


def parse_bots_json(raw):
    """Parse a BOTS_JSON string into the canonical registry, or {}."""
    if not raw or not isinstance(raw, str):
        return {}
    raw = raw.strip()
    # systemd EnvironmentFile does not strip single quotes, so a
    # shell-style BOTS_JSON='{...}' reaches us with literal quotes and
    # silently fell back to the example bot (found live 2026-12-21).
    # Tolerate one surrounding quote pair; correct emitters
    # (deploy/gen_bot_env.py) write proper systemd quoting.
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        raw = raw[1:-1]
    try:
        return normalize_bots(json.loads(raw))
    except Exception:
        return {}


def load_bots(env=None, default=None):
    """Load the registry from BOTS_JSON, else BOTS_JSON_FILE.

    ``default`` (any historical shape) is normalized and returned when
    neither variable yields a usable registry; with no default, {}.
    """
    env = os.environ if env is None else env
    bots = parse_bots_json(env.get("BOTS_JSON"))
    if bots:
        return bots
    path = env.get("BOTS_JSON_FILE")
    if path:
        try:
            with open(path, "r") as fh:
                bots = normalize_bots(json.load(fh))
        except Exception:
            bots = {}
        if bots:
            return bots
    return normalize_bots(default) if default is not None else {}
