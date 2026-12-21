"""shim_decide.py — ONE decide classification + wording for all Telegram approval paths.

Used by:
  telegram-daemon.py  — the /approve | /deny | /always-allow command,
  tg_approve_form.py  — the Web App approval form,
  tg_panel.py         — the control panel Mini App.

The shim decide contract is FIXED and this module does not change it:
  POST /v1/muse/decide {"approve": bool, "always": bool}
    -> 200 on success (the decision landed, Muse resumes)
    -> 409 with the reason message on a decide failure. Two sub-cases,
       told apart ONLY by the reason text:
         * "no matching <action> button ... (buttons: ...)" — the card IS
           still pending, it just has different buttons. The driver now
           opens a Review-only card's Review step and retries the
           decision before it ever reports this, so a nobutton here
           means even the revealed buttons had no match.
         * anything else (e.g. "no approval card on the page") — the
           approval is genuinely gone.
    -> anything else (400 bad body, 500 unhandled, unreachable shim) is an
       error, not an expiry.

Decision wording (2026-11-30 fix — the owner: approvals get stuck on
wording). Every surface (Telegram commands, inline buttons, the Web App
form, the Mini App, the control panel) used to compare decision strings
literally — only "approve" / "always" / "deny" were accepted, and the
driver only clicked a button labelled exactly "Approve" / "Always
allow". The Muse card also says "Allow once", "Always approve", and
sometimes shows ONLY a "Review" button that reveals the real buttons.
normalize_decision() below is the ONE normaliser: every handler runs
the raw decision through it, so any wording maps to the canonical
approve_once | approve_always | deny. "review" is never a decision —
is_review_decision() identifies it; the driver performs the Review step
and still resolves the pending decision. The JS mirror is
normalizeApprovalDecision in tg_miniapp/app.js (and the panel inline
script); the button-label mirror is classifyApprovalButton in
muse-approvals.mjs. Keep all three in sync.

One classification, one wording per kind, shared by all three paths, so
The owner gets the same answer no matter which bot or which surface they
approves from. No path re-implements the 409 rules, and no path invents
its own wording.
"""

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

OK = "ok"
EXPIRED = "expired"
NOBUTTON = "nobutton"
ERROR = "error"

# Canonical decisions. Every handler normalises the raw decision string
# to one of these before looking up the shim booleans.
APPROVE_ONCE = "approve_once"
APPROVE_ALWAYS = "approve_always"
DENY = "deny"
CANONICAL_DECISIONS = (APPROVE_ONCE, APPROVE_ALWAYS, DENY)

# (approve, always) shim booleans per canonical decision.
DECISION_SPECS = {
    APPROVE_ONCE: {"approve": True, "always": False, "label": "Approved"},
    APPROVE_ALWAYS: {"approve": True, "always": True, "label": "Always allowed"},
    DENY: {"approve": False, "always": False, "label": "Denied"},
}

_ONCE_FIRST_WORDS = ("approve", "allow", "confirm", "yes", "continue", "ok")
_DENY_FIRST_WORDS = ("deny", "decline", "reject", "refuse")
_DENY_PHRASES = (
    "don't allow", "dont allow", "do not allow", "never allow",
    "don't approve", "do not approve", "never approve",
    "no", "no thanks", "not now",
)
_REVIEW_PHRASES = ("review", "details", "view details", "show details", "see details", "more details")


def _norm_decision_text(value):
    # Lowercase, split camelCase, turn _/- into spaces, drop punctuation
    # except apostrophes, collapse whitespace. Examples: alwaysAllow
    # becomes always allow; approve_once becomes approve once.
    if value is None:
        return ""
    s = str(value)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = s.replace("\u2018", "'").replace("\u2019", "'")
    s = s.lower().replace("_", " ").replace("-", " ")
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def normalize_decision(value):
    """Map ANY wording of a decision to a canonical decision, or None.

    approve_once:  approve, allow, approve once, allow once, allow for
      this task, approve for this task, confirm, yes, continue, once,
      just once, this once, one time, approve_once, allowOnce, ...
    approve_always: always, always approve, always allow, allow always,
      approve always, always allow for this task, approve forever,
      alwaysAllow, always_allow, ...
    deny: deny, decline, reject, refuse, don't allow, do not allow,
      never allow, no, ...
    Returns None for anything else — including 'review', which is not a
    decision (see is_review_decision)."""
    t = _norm_decision_text(value)
    if not t:
        return None
    words = t.split(" ")
    first = words[0]
    has = lambda w: w in words  # noqa: E731
    if first == "review" or t in _REVIEW_PHRASES:
        return None
    if (
        first in _DENY_FIRST_WORDS
        or t in _DENY_PHRASES
        or t.startswith(("don't allow", "do not allow", "never allow"))
    ):
        return DENY
    if (has("always") or has("forever")) and (has("allow") or has("approve")):
        return APPROVE_ALWAYS
    if t == "always":
        return APPROVE_ALWAYS
    if (
        first in _ONCE_FIRST_WORDS
        or t in ("once", "just once", "this once", "one time")
    ):
        return APPROVE_ONCE
    return None


def is_review_decision(value):
    """True when the raw value asks for the Review step, not a decision.
    A Review request opens the card's Review step and must still resolve
    to a canonical decision afterwards — it is never, by itself, an
    approval or a denial."""
    t = _norm_decision_text(value)
    if not t:
        return False
    return t.split(" ")[0] == "review" or t in _REVIEW_PHRASES

_FOLLOWUP_SETTLE_SECONDS = 3   # Muse needs a moment to resume after a decide


def classify_decide(status, message):
    """Pure classifier: shim HTTP status + shim error message -> (kind, detail).

    status is the HTTP status of the /v1/muse/decide response (200 on
    success); message is the shim's own reason text where one was returned.
    Returns (kind, detail) with kind one of ok | expired | nobutton | error.
    """
    message = (message or "").strip()
    if status == 200:
        return OK, ""
    if status == 409:
        low = message.lower()
        if "no matching" in low and "button" in low:
            return NOBUTTON, message
        if message:
            return EXPIRED, message
        return ERROR, "shim HTTP 409 with no reason"
    return ERROR, message or ("shim HTTP %d" % status)


def extract_shim_message(exc):
    """Best-effort reason from a shim failure: prefer the JSON error message
    the shim returned over the bare HTTP status line, so the user sees e.g.
    'no matching approve button ... (buttons: ...)' instead of
    'HTTP Error 500: Internal Server Error'. Returns "" when there is none.
    """
    body = b""
    try:
        if hasattr(exc, "read"):
            body = exc.read() or b""
    except Exception:
        body = b""
    if body:
        raw = body.decode(errors="replace") if isinstance(body, bytes) else str(body)
        try:
            msg = (json.loads(raw) or {}).get("error", {}).get("message")
            if msg:
                return str(msg)
            return ""  # valid JSON, no error.message
        except Exception:
            pass
        raw = raw.strip()
        if raw and not raw.startswith("<"):
            return raw
    return ""


_WANTED_ACTION_LABELS = {
    "always-allow": "Always approve",
    "always": "Always approve",
    "approve": "Approve once",
    "deny": "Deny",
}


def _decision_options(buttons):
    """Filter a raw "(buttons: ...)" list down to the labels that are
    actual decision options (once / always / deny / review), in order,
    deduped. Page chrome ("Main chat", "Channels", ...) is dropped, so
    The owner never again sees a card's buttons listed as a dump of the
    whole Muse sidebar. Returns [] when nothing decision-like is there.
    """
    out = []
    for raw in (buttons or "").split(","):
        label = (raw or "").strip()
        if not label or label in out:
            continue
        if normalize_decision(label) is not None or is_review_decision(label):
            out.append(label)
    return out[:6]


def nobutton_message(reason):
    """Human-readable message for a 'no matching button' 409: the card is
    still waiting, its buttons are listed, and the user is told what to
    do instead of being told it expired. Identical wording on every path.

    2026-12-01 cards fix: the old message dumped the raw button list,
    which (from the driver's old page-wide 'anywhere' mode) was the
    whole Muse sidebar — "Main chat, Channels, WhatsApp Channel
    conversation, ..." — and never said WHICH action was missing. Now
    it names the wanted action ("no 'Always approve' button") and lists
    only the real options the card offers ("Allow once and Deny"), so
    The owner can decide from the message itself.
    """
    reason = reason or ""
    wanted = ""
    m = re.search(r"no matching (\S+) button", reason)
    if m:
        wanted = _WANTED_ACTION_LABELS.get(m.group(1).lower(), "")
        if not wanted:
            wanted = m.group(1).replace("-", " ").replace("_", " ")
    buttons = ""
    m = re.search(r"\(buttons:\s*([^)]*)\)", reason)
    if m:
        buttons = m.group(1).strip()
    options = _decision_options(buttons)
    if options:
        if len(options) == 1:
            offers = options[0]
        else:
            offers = ", ".join(options[:-1]) + " and " + options[-1]
        if wanted:
            msg = ("This approval is still waiting — there is no '%s' "
                   "button on it. It offers: %s. " % (wanted, offers))
        else:
            msg = ("This approval is still waiting. It offers: %s. " % offers)
    else:
        msg = ("This approval is still waiting, but it has no Approve/Deny "
               "button. ")
    if "review" in [o.lower() for o in options]:
        # The driver already opened the Review step and retried; the
        # revealed buttons still had no match, so the Web UI is the
        # genuine fallback now — not the first resort it used to be.
        msg += ("Its Review step was already opened and still showed no "
                "Approve/Allow button — open the card in the Muse Web UI "
                "to act on it there.")
    else:
        msg += "Open the card in the Muse Web UI to act on it."
    return msg


def expired_message(bot=None):
    """The approval is gone — no card waiting. One wording on every path;
    the panel names the bot because it covers five of them."""
    if bot:
        return "No approval waiting for %s — it may have expired." % bot
    return "No approval waiting — it may have expired."


def error_message(detail):
    """Muse could not be reached to decide. One wording on every path."""
    return "Could not reach Muse to decide: " + (detail or "unknown error")


def call_shim_decide(url, approve, always, timeout=60):
    """POST a decide to a shim and classify the outcome.

    url is the full decide URL (e.g. http://127.0.0.1:8791/v1/muse/decide).
    Returns (ok, kind, detail) with kind one of ok | expired | nobutton |
    error — the same triple every path uses. Never raises.
    """
    try:
        body = json.dumps({"approve": approve, "always": always}).encode()
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                resp.read()
            except Exception:
                pass  # 200 already landed; a body-read failure must not flip it to error
        return True, OK, ""
    except urllib.error.HTTPError as e:
        message = extract_shim_message(e)
        kind, detail = classify_decide(e.code, message)
        return False, kind, detail
    except Exception as e:
        return False, ERROR, "shim unreachable: %s" % e


def followup_read(url, timeout=60, settle_seconds=_FOLLOWUP_SETTLE_SECONDS):
    """After a successful decide, fetch what Muse says next.

    Sleeps settle_seconds first (Muse needs a moment to resume), then GETs
    the shim's /v1/muse/read and returns its "messages" list (possibly
    empty). Never raises: any failure returns [] and the decide still
    counts as done — the caller must not treat an empty list as a failure.
    """
    if settle_seconds:
        time.sleep(settle_seconds)
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    msgs = data.get("messages", [])
    if not isinstance(msgs, list):
        return []
    out = [m for m in msgs if isinstance(m, str) and m]
    return out[-10:]  # cap: the last 10 messages are enough


# ---------------------------------------------------------------------------
# Always-allow store (2026-12-01 — the owner: "Always approve" repeats).
#
# ROOT CAUSE (verified 2026-12-01 on the example bot, shim 8791): the
# "N tasks need review" card's Review step reveals a per-task permission
# dialog ("Bot wants to look up information online. This is for the
# scheduled task \"Event Hook:a2a Intake\".") whose buttons are ONLY
# "Allow once" and "Deny". There is NO "Always allow" button on that
# dialog, so every "Always approve" tap failed with nobutton and decided
# nothing — the approval stayed pending and re-prompted ~10 min later
# while "Approve once" taps landed (one task consumed per tap).
# Normalisation was NOT the bug: every surface already sends
# approve_always and the shim already forwards always=true; Muse simply
# offers no always button for this card type. Nothing on our side
# remembered the Always intent either — there was no always-allow store
# at all, so each new queued task had to be hand-decided again.
#
# FIX: the owner's Always tap is honoured on OUR side. decide_user_always
# tries the real always button first; when Muse offers no always button
# but does offer a once button, it records the intent in the store
# (scoped below) and decides the current card once. maybe_auto_approve
# lets the prompters (daemon check_approval_note, approval-block-watch)
# auto-decide a later identical approval the same way, so one Always tap
# stops the repeats. The driver keeps its strict rule — an always
# decision never clicks a one-time button BY ITSELF; the fallback is an
# explicit, logged, second decide made by this module only after the
# owner tapped Always (or a stored always-allow matched).
#
# SCOPING (never silently broadened): a record is keyed by (bot, card
# signature, scheduled-task names, permission cores). The card signature
# strips the volatile leading count ("25 tasks need review" ->
# "tasks need review") so a recount does not defeat the match, but the
# task names + permission cores do the real scoping: a later approval
# only matches when every task it names and every permission core it
# shows was already in the record. A task that gains a NEW permission
# (e.g. an external write where the recorded task only ever did web
# lookup + SSH) does NOT match — the owner is asked again. Normal (non-task)
# approvals have no task/cores, so they match on the exact card text.
# ---------------------------------------------------------------------------

# Overridable for tests (same pattern as tg_secure_form.BASE_DIR).
# Directory from TG_ALWAYS_ALLOW_DIR, else <TG_SECURE_DIR>/always-allow.
ALWAYS_ALLOW_DIR = os.environ.get(
    "TG_ALWAYS_ALLOW_DIR",
    os.path.join(os.environ.get("TG_SECURE_DIR", "./tg-secure"),
                 "always-allow"))

# Live labels use TYPOGRAPHIC quotes around the task name:
# scheduled task \u201cEvent Hook:a2a Intake\u201d — match ASCII and curly.
_TASK_NAME_RE = re.compile(
    r"scheduled task\s+[\"\u201c]([^\"\u201d]+)[\"\u201d]", re.IGNORECASE)
# Stable permission core: "Allow ... ?" at a label boundary — everything
# up to the "?", before Muse's paraphrased "Bot wants to ..." suffix,
# which varies render to render ("connect to a remote server" vs "look
# up information online" for the same permission). Anchored at a label
# start (or ", ") and excluding commas so one core can never swallow
# across labels — the detail joins labels with ", ", and the first
# "Allow" in a span is often the dialog-level "Allow once" button.
_ALLOW_CORE_RE = re.compile(r"(?:^|[,;]\s)Allow\s+([^?,]+)\?",
                            re.IGNORECASE | re.MULTILINE)


def approval_signature(text):
    """Stable signature for an approval card's text.

    Lowercases, collapses whitespace, strips the volatile leading count
    ("25 tasks need review" -> "tasks need review") and the trailing
    Review gateway line. Two renders of the same approval type share a
    signature even when the count moved between them — which is exactly
    what used to make the Mini App's exact-text "changed" guard drop
    Always taps (see tg_miniapp._handle_approve_decide).
    """
    t = _norm_decision_text(text)
    t = re.sub(r"^\d+\s+tasks?\s+need\s+review\s*", "tasks need review ", t)
    t = re.sub(r"\s+review$", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _labels_span(detail):
    """The comma-joined button labels inside a nobutton detail, or the
    whole detail when the "(buttons: ...)" span is absent.

    Text appended after the "; the card was left untouched" marker —
    the caller's probed approval-details text, merged in by
    _merge_labels — is kept too: it may carry a permission row the
    button list hid, and the parser must see it. A plain detail has
    nothing after the marker, so this changes nothing for it.
    """
    m = re.search(r"\(buttons:\s*(.*)\);\s*the card was left untouched",
                  detail or "", re.S)
    if m:
        span = m.group(1)
        rest = (detail or "")[m.end():]
        if rest.strip():
            return span + "\n" + rest
        return span
    return detail or ""


def parse_review_labels(labels_text):
    """Extract (tasks, cores) from a nobutton detail / labels dump.

    tasks: set of scheduled-task names seen in `scheduled task "NAME"`.
    cores: set of stable permission cores ("Allow ... ?" prefixes).
    Both are empty for a normal (non-task) approval card.
    """
    span = _labels_span(labels_text)
    tasks = set(_TASK_NAME_RE.findall(span))
    cores = set()
    for m in _ALLOW_CORE_RE.finditer(span):
        c = "allow " + re.sub(r"\s+", " ", m.group(1)).strip().lower() + "?"
        # The dialog-level "Allow once" is a decision button, not a
        # permission row — it has no "?" so the regex never matches it.
        if c:
            cores.add(c)
    return tasks, cores


def labels_have_once(labels_text):
    """True when the revealed buttons include a one-time allow/approve
    button. Mirrors the JS classifier's once rule (first word
    approve/allow/confirm/yes/continue/ok) over the comma-joined label
    list. The permission rows ("Allow Bot to connect ...?") also classify
    as once — they ARE one-time allows — and the dialog-level "Allow
    once" comes first in DOM order, which is what the driver clicks."""
    span = _labels_span(labels_text)
    for chunk in span.split(","):
        t = _norm_decision_text(chunk)
        if not t:
            continue
        first = t.split(" ")[0]
        if first in _ONCE_FIRST_WORDS:
            return True
        if t in ("once", "just once", "this once", "one time"):
            return True
    return False


def _always_allow_key(bot, sig, tasks, cores):
    raw = json.dumps([bot, sig, sorted(tasks or []), sorted(cores or [])],
                     sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def _always_allow_dir():
    try:
        os.makedirs(ALWAYS_ALLOW_DIR, exist_ok=True)
        os.chmod(ALWAYS_ALLOW_DIR, 0o700)
        return ALWAYS_ALLOW_DIR
    except Exception:
        return None


def record_always(bot, card_text, labels_text="", user_id=None, source=""):
    """Record the owner's Always intent for an approval. Returns the
    record dict, or None when the store is unavailable. The record is
    scoped by (bot, card signature, task names, permission cores) — see
    the module note above. Never raises."""
    try:
        d = _always_allow_dir()
        if not d:
            return None
        sig = approval_signature(card_text)
        tasks, cores = parse_review_labels(labels_text or "")
        key = _always_allow_key(bot, sig, tasks, cores)
        rec = {
            "bot": bot,
            "sig": sig,
            "tasks": sorted(tasks),
            "cores": sorted(cores),
            "card_text": (card_text or "")[:500],
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "by_user_id": user_id,
            "source": source,
        }
        path = os.path.join(d, key + ".json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(rec, fh, ensure_ascii=False)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        return rec
    except Exception:
        return None


def list_always(bot=None):
    """All stored always-allow records, optionally for one bot. Never raises."""
    out = []
    try:
        d = ALWAYS_ALLOW_DIR
        if not os.path.isdir(d):
            return out
        for name in sorted(os.listdir(d)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as fh:
                    rec = json.load(fh)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if bot is not None and rec.get("bot") != bot:
                continue
            out.append(rec)
    except Exception:
        return out
    return out


def has_always_records(bot):
    """True when the bot has any stored always-allow. Cheap pre-check so
    the prompters skip the Review probe entirely when nothing is stored."""
    return bool(list_always(bot))


def find_always(bot, card_text, labels_text=""):
    """Return the stored record matching this approval, or None.

    Same bot, same card signature, and the task/core subset rules: the
    current approval's parsed scope must sit inside the record's scope.
    A new task or a new permission never matches — the owner is asked
    again. Two deliberate leniencies, both still scoped by the
    permission cores (which name the task: "... for EVENT HOOK...?"):
    a record stored before the task name parsed (tasks empty) still
    matches when its cores cover the current cores; and an approval
    that parses to nothing at all only matches a record that is
    likewise scopeless (a normal card) — never a task record. A third
    leniency (2026-12-01 follow-up): an approval that names its
    task but shows NO cores — the rendering hid the permissions —
    still matches a record whose cores name that same task, because
    empty cores mean "could not see", not "no permissions". A visible
    NEW permission (cores present, not a subset) never matches."""
    sig = approval_signature(card_text)
    tasks, cores = parse_review_labels(labels_text or "")
    for rec in list_always(bot):
        if rec.get("sig") != sig:
            continue
        rtasks = set(rec.get("tasks") or [])
        rcores = set(rec.get("cores") or [])
        if tasks or cores:
            # Current approval has parsed scope: it must sit inside
            # the record's. Task names must be a subset when both
            # sides name tasks; a record with no task names still
            # matches when its cores cover the current cores.
            if tasks and rtasks and not set(tasks) <= rtasks:
                continue
            if tasks and not rtasks:
                # The record names no tasks. It still matches when the
                # current cores sit inside its cores (the old rule),
                # OR when the current approval parsed to NO cores at
                # all and every task it names is named inside the
                # record's cores ("... for EVENT HOOK:A2A INTAKE?").
                # Empty cores mean "the rendering hid the permissions"
                # (2026-12-01: the merged driver stopped
                # reporting the stack permission row), not "no
                # permissions" — failing closed on that stalls the
                # queue with a blocked DM even though the owner already
                # always-allowed this task. A genuinely NEW permission
                # that IS visible (cores present, not a subset) still
                # does not match — see the two checks below.
                if cores and rcores and set(cores) <= rcores:
                    pass
                elif not cores and rcores and all(
                        any(t.lower() in c.lower() for c in rcores)
                        for t in tasks):
                    pass
                else:
                    continue
            if cores and rcores and not set(cores) <= rcores:
                continue
            if cores and not rcores:
                continue
        else:
            # Nothing parsed (a normal card): only a scopeless record
            # matches. A task record never matches a scopeless approval.
            if rtasks or rcores:
                continue
        return rec
    return None


def _merge_labels(detail, extra_labels=""):
    """One labels string for parsing/recording: the nobutton detail plus
    the probed approval-details text when a caller has it (the dialog /
    stack text may carry a permission row the button list does not).
    Never raises."""
    try:
        parts = [detail or ""]
        if extra_labels:
            parts.append(str(extra_labels))
        # Comma-joined, like the button list itself: a permission core
        # ("Allow X to ...?") at the join must still match the core
        # regex, which anchors on a start or a ", " boundary.
        return ", ".join(p for p in parts if p)
    except Exception:
        return detail or ""


def decide_user_always(bot, card_text, decide_fn, user_id=None, source="",
                       extra_labels=""):
    """Carry out the owner's Always tap for one approval.

    decide_fn(approve, always) -> (ok, kind, detail) is the caller's
    shim transport (same triple as call_shim_decide). Returns
    (ok, kind, detail, info); info carries fallback_once (True when Muse
    offered no always button and the current card was decided once
    instead), the task name when one was identified, a user-facing note,
    and the stored record. The owner's decision is always recorded as
    approve_always by the caller — the fallback only changes which Muse
    button was clicked, never what the owner asked for.

    extra_labels: probed approval-details text (title + details) when
    the caller already fetched it — merged into the labels the record
    is scoped by, so the stored permission cores survive a rendering
    that hides them from the button list.
    """
    ok, kind, detail = decide_fn(True, True)
    if ok:
        rec = record_always(bot, card_text,
                            _merge_labels("", extra_labels), user_id, source)
        return True, OK, "", {"fallback_once": False, "note": "",
                              "task": None, "record": rec}
    if kind == NOBUTTON and labels_have_once(detail):
        # Muse offers no always button for this card, but does offer a
        # once button: the tap IS the consent — store it, then decide
        # the current card once so this task proceeds now.
        rec = record_always(bot, card_text,
                            _merge_labels(detail, extra_labels), user_id, source)
        ok2, kind2, detail2 = decide_fn(True, False)
        if ok2:
            tasks, _cores = parse_review_labels(
                _merge_labels(detail, extra_labels))
            task = sorted(tasks)[0] if tasks else None
            note = ("Muse doesn't offer an Always button for this one — "
                    "saved as always-allow%s, so repeats like it will be "
                    "approved automatically."
                    % (" for '%s'" % task if task else ""))
            return True, OK, "", {"fallback_once": True, "note": note,
                                  "task": task, "record": rec}
        return False, kind2, detail2, {"fallback_once": False, "note": "",
                                       "task": None, "record": rec}
    return False, kind, detail, {"fallback_once": False, "note": "",
                                 "task": None, "record": None}


_AUTO_APPROVE_LOCKS = {}
_AUTO_APPROVE_LOCKS_GUARD = threading.Lock()


def _auto_approve_lock(bot):
    with _AUTO_APPROVE_LOCKS_GUARD:
        return _AUTO_APPROVE_LOCKS.setdefault(bot, threading.Lock())


def maybe_auto_approve(bot, card_text, decide_fn, extra_labels=""):
    # Serialize per bot: daemon and approval-watch can race the same
    # card; the probe IS a decide when an Always button exists, so two
    # concurrent probes could double-decide. Second caller re-checks
    # after the first finishes and sees the card gone/no-match.
    with _auto_approve_lock(bot):
        return _maybe_auto_approve_locked(bot, card_text, decide_fn,
                                          extra_labels)


def _maybe_auto_approve_locked(bot, card_text, decide_fn, extra_labels=""):
    """Auto-decide a pending approval under a stored always-allow.

    Used by the prompters (daemon check_approval_note, approval-block
    watch) BEFORE they DM the owner. Probes with always first: when Muse
    offers an Always button the probe IS the decide. On nobutton the
    revealed task/cores are compared with the store; only on a match is
    the card decided once. Never decides anything that is not in the
    store. Returns (auto_decided, kind, detail, info). Never raises.

    extra_labels: probed approval-details text (title + details) when
    the caller already fetched it — merged into the labels the match
    is judged on, so a permission row the button list hides can still
    scope (or fail) the match.
    """
    try:
        if not has_always_records(bot):
            return False, None, "", {"reason": "no-store"}
        # Pre-match BEFORE any decide: the always probe IS the decide
        # when the card has an Always button, so probing an unmatched
        # card would approve something the owner never always-allowed.
        if not find_always(bot, card_text, extra_labels):
            tasks, cores = parse_review_labels(extra_labels)
            return False, NOBUTTON, "", {
                "reason": "no-match",
                "parsed_tasks": sorted(tasks),
                "parsed_cores": sorted(cores)}
        ok, kind, detail = decide_fn(True, True)
        if ok:
            rec = record_always(bot, card_text,
                                _merge_labels("", extra_labels), None, "auto")
            return True, OK, "", {"fallback_once": False, "auto": True,
                                  "record": rec}
        if kind == NOBUTTON:
            labels = _merge_labels(detail, extra_labels)
            if not find_always(bot, card_text, labels):
                tasks, cores = parse_review_labels(labels)
                return False, NOBUTTON, detail, {
                    "reason": "no-match",
                    "parsed_tasks": sorted(tasks),
                    "parsed_cores": sorted(cores)}
            if not labels_have_once(detail):
                return False, NOBUTTON, detail, {"reason": "no-once-button"}
            ok2, kind2, detail2 = decide_fn(True, False)
            if ok2:
                tasks, _cores = parse_review_labels(labels)
                return True, OK, "", {
                    "fallback_once": True, "auto": True,
                    "task": sorted(tasks)[0] if tasks else None}
            return False, kind2, detail2, {"reason": "once-failed"}
        if kind == EXPIRED:
            return False, EXPIRED, detail, {"reason": "expired"}
        return False, kind, detail, {"reason": "error"}
    except Exception as e:
        return False, ERROR, "auto-approve failed: %s" % e, {"reason": "error"}

