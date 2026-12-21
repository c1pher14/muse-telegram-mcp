"""Example ASGI host for the Telegram Mini App + Web App forms.

The mcp/tg_*.py modules are ASGI handlers, not a server: something has
to mount them. This file is that something, kept deliberately small so
you can copy it into your own deployment (or mount the same handlers in
an ASGI app you already run).

Run it (single worker is REQUIRED — tg_stream's stream registry lives
in process memory; a second worker would not see the first's streams):

    pip install uvicorn
    OWNER_ID=<your telegram user id> \
    BOTS_JSON_FILE=/opt/muse-telegram-mcp/bots.json \
    TG_SECURE_DIR=/opt/muse-telegram-mcp/tg-secure \
    BOT_TOKEN_DIR=/opt/muse-telegram-mcp/tokens \
    python3 -m uvicorn miniapp_host:app \
        --app-dir /opt/muse-telegram-mcp/deploy \
        --host 127.0.0.1 --port 8443 --workers 1

Bind loopback only and put an HTTPS reverse proxy in front (see
deploy/README.md): Telegram requires Mini App / web_app URLs to be
public HTTPS, and these handlers must never be reachable except through
that proxy. Auth is per-handler (Telegram initData + owner check +
one-time/session tokens); there is no extra login layer to add here.
"""

import os
import sys

# The tg_* handlers import each other by bare module name from mcp/.
_MCP_DIR = os.environ.get(
    "MCP_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp"))
if _MCP_DIR not in sys.path:
    sys.path.insert(0, _MCP_DIR)

from tg_approve_form import handle_tg_approve      # noqa: E402
from tg_miniapp import handle_tg_miniapp           # noqa: E402
from tg_panel import handle_tg_panel               # noqa: E402
from tg_secure_form import handle_tg_secure        # noqa: E402
from tg_stream import handle_tg_stream             # noqa: E402

# Each handler returns True when it answered, False for foreign paths.
_HANDLERS = (
    handle_tg_miniapp,   # /tg-app, /tg-chat, /tg-approvals, ...
    handle_tg_stream,    # /tg-session, /tg-stream-start, /tg-stream
    handle_tg_panel,     # /tg-panel, /tg-panel-state, /tg-panel-decide
    handle_tg_approve,   # /tg-approve, /tg-approve-decide
    handle_tg_secure,    # /tg-secure, /tg-secure-submit, /tg-secure-status
)


async def app(scope, receive, send):
    if scope.get("type") != "http":
        return
    for handler in _HANDLERS:
        if await handler(scope, receive, send):
            return
    body = b"not found"
    await send({
        "type": "http.response.start",
        "status": 404,
        "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode())],
    })
    await send({"type": "http.response.body", "body": body})
