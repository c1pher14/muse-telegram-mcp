let bot = null;
let sessionToken = null;
let currentChat = null;
let threadsOffset = 0;
let chatOffset = 0;
let lastSeq = 0;
let activeStreamId = null;
let streaming = false;
// Phone-proof round: a stream is bound to the chat it started in.
// Content arriving while the user views another chat is buffered,
// never rendered into the wrong chat; switching back repaints it and
// stream end reconciles from /tg-chat.
let activeStreamChat = null;
let streamBufferedText = "";
let reconnectAttempts = 0;
let attachedFileName = null;
let attachedFileBytes = 0;
let pendingNewThread = false;
let freshOpen = false;
let mediaPanelOpen = false;
let reauthAttempted = false;
let reauthPromise = null; // single-flight reauth (round 3)
let firstThreadTitle = null;
let firstThreadTarget = null;
let firstPageChats = [];
// Fold-in round, Bug 2: per-thread client cache so switching chats paints
// from memory instead of re-paging /tg-chat through the slow driver.
let threadCache = {};
let currentThreadTitle = null;
let currentThreadUrl = null;
let lastChatData = null;
let optimisticBubbleEl = null;
let optimisticText = null;
let adoptThreadAfterSend = false;
let lastHistoryRefreshAt = 0;
// Fix round, Bug 1: set on every fresh open (openThread / full reload in
// refreshCurrentThread); consumed by refreshThreadDelta's final clear.
// loadChat deliberately does NOT clear it — the first page scrolls before
// any older history is prepended, and the flag must survive until the
// opening delta refresh lands.
let scrollToBottomPending = false;
// Round 2 (Nov 30): the round-1 scroll code was correct arithmetic on a
// container that never scrolled — see app.css #messages. pinToBottom is
// the user's intent ("at / wants the newest message"); scrollGen scopes
// delayed re-scrolls to the open that scheduled them. A scroll listener
// on #messages keeps the pin honest: any scroll landing away from the
// bottom clears it, any landing at the bottom sets it — programmatic
// scrolls included, so no suppression bookkeeping is needed.
let pinToBottom = true;
let scrollGen = 0;
// Fix round, Bug 4: monotonic counter for pending-send ids.
let pendingSeq = 0;

const CHAT_PAGE_SIZE = 100;
const MAX_HISTORY_MESSAGES = 500;

// Round 2: build stamp. The phone must show which bundle is actually
// running, so a stale WebView can be told apart from a live bug.
// index.html carries the same string statically AND in the ?v= query
// strings; if the stamp on the phone disagrees with the deployed
// version, the WebView is running stale code. Bump on every deploy.
const MINIAPP_BUILD = "20261222-miniapp4";
if (typeof window !== "undefined") { try { window.MINIAPP_BUILD = MINIAPP_BUILD; } catch (e) {} }

// --- Round A (Nov 30): native-app platform layer -----------------------
// Telegram WebApp platform behaviour, keyboard avoidance, haptics,
// BackButton / MainButton. Every Telegram call is feature-detected and
// try/catch-guarded: outside Telegram (desktop browser, tests) the app
// must work exactly as before, just without the native chrome.

let telegramChromeWired = false;
let telegramBackHandlerWired = false;
let telegramMainHandlerWired = false;
let keyboardAvoidanceWired = false;
let chatSearchWired = false;

function telegramWebApp() {
  try {
    return (typeof window !== "undefined" && window.Telegram && window.Telegram.WebApp) || null;
  } catch (e) {
    return null;
  }
}

// "ios" / "android" / "unknown" — from Telegram.WebApp.platform, never
// from the user-agent string (the WebView UA lies; the platform field
// is what Telegram itself reports).
function telegramPlatform() {
  const tg = telegramWebApp();
  const p = tg && typeof tg.platform === "string" ? tg.platform.toLowerCase() : "";
  if (p === "ios" || p === "android") return p;
  return "unknown";
}

function isIOS() { return telegramPlatform() === "ios"; }
function isAndroid() { return telegramPlatform() === "android"; }

// Haptics, Telegram-native when available, navigator.vibrate fallback
// otherwise, silent no-op when neither exists. kind: "impact" (style
// light/medium/heavy), "notification" (style success/warning/error),
// "selection" (no style).
function haptic(kind, style) {
  try {
    const tg = telegramWebApp();
    const hf = tg && tg.HapticFeedback;
    if (hf) {
      if (kind === "impact" && typeof hf.impactOccurred === "function") {
        hf.impactOccurred(style || "light");
        return true;
      }
      if (kind === "notification" && typeof hf.notificationOccurred === "function") {
        hf.notificationOccurred(style || "success");
        return true;
      }
      if (kind === "selection" && typeof hf.selectionChanged === "function") {
        hf.selectionChanged();
        return true;
      }
    }
    if (kind === "impact" && typeof navigator !== "undefined" && navigator.vibrate) {
      try { navigator.vibrate(style === "heavy" ? 20 : style === "medium" ? 12 : 8); } catch (e) {}
      return true;
    }
  } catch (e) {}
  return false;
}

// Pure keyboard math, exported for unit tests: how much of the layout
// viewport the keyboard covers. innerH = window.innerHeight (layout
// viewport), vvH/vvTop = visualViewport.height / .offsetTop. On Android
// the WebView resizes the layout viewport when the keyboard opens, so
// innerH - vvH is ~0 and no inset is needed; on iOS the layout
// viewport stays put while the visual viewport shrinks, so the gap IS
// the keyboard and the composer must be padded up by exactly that much.
function keyboardHeightFrom(innerH, vvH, vvTop) {
  const inner = Number(innerH) || 0;
  const vv = Number(vvH) || 0;
  const top = Number(vvTop) || 0;
  if (!inner || !vv) return 0;
  const kb = inner - vv - top;
  return kb > 0 ? kb : 0;
}

// Live keyboard inset: writes --kb-height on <html>; the composer pads
// its bottom by that amount (app.css), so the input row rides above
// the keyboard instead of hiding behind it. Returns the height applied.
function applyKeyboardInset() {
  let kb = 0;
  try {
    if (typeof window !== "undefined" && window.visualViewport) {
      kb = keyboardHeightFrom(window.innerHeight, window.visualViewport.height, window.visualViewport.offsetTop || 0);
    }
  } catch (e) {
    kb = 0;
  }
  try {
    if (typeof document !== "undefined" && document.documentElement && document.documentElement.style) {
      document.documentElement.style.setProperty("--kb-height", kb + "px");
    }
  } catch (e) {}
  return kb;
}

function setupKeyboardAvoidance() {
  if (keyboardAvoidanceWired) return;
  keyboardAvoidanceWired = true;
  try {
    if (typeof window !== "undefined" && window.visualViewport && typeof window.visualViewport.addEventListener === "function") {
      const onVv = function () {
        applyKeyboardInset();
        // Keyboard opening while pinned to the bottom: keep the newest
        // message visible above the keyboard. Settled, not instant: the
        // composer pads up over a 200ms transition, so a synchronous
        // scrollToBottom here scrolls against the still-tall box and is
        // a no-op — the last message then ends up hidden below the
        // composer once the box shrinks (caught by shot-bugs on Android:
        // last bubble 62px under the composer top, scrollTop stuck at 0).
        // The 300/800ms re-fires land after the transition and scroll
        // against the shrunk box. Only when already pinned, so a user
        // reading history is never yanked.
        try {
          if (pinToBottom && !$("view-chat").hidden) scrollToBottomSettled();
        } catch (e) {}
      };
      window.visualViewport.addEventListener("resize", onVv);
      window.visualViewport.addEventListener("scroll", onVv);
    }
  } catch (e) {}
  try {
    if (typeof window !== "undefined" && typeof window.addEventListener === "function") {
      window.addEventListener("resize", function () { applyKeyboardInset(); });
    }
  } catch (e) {}
  const input = $("prompt-input");
  if (input) {
    // iOS animates the keyboard in over ~250-350ms; re-apply the inset
    // after it lands so the composer ends up exactly above it.
    input.addEventListener("focus", function () {
      setTimeout(function () {
        applyKeyboardInset();
        try { if (pinToBottom && !$("view-chat").hidden) scrollToBottom(); } catch (e) {}
      }, 350);
    });
    input.addEventListener("blur", function () {
      setTimeout(function () { applyKeyboardInset(); }, 100);
    });
  }
}

// Which top-level view is on screen right now (threads/chat/approvals/
// secure), derived from the DOM, not from a shadow variable.
function currentViewName() {
  const names = ["threads", "chat", "approvals", "secure"];
  for (let i = 0; i < names.length; i++) {
    const el = $("view-" + names[i]);
    if (el && el.hidden === false) return names[i];
  }
  return "threads";
}

// One-level back: close the context menu, then the media panel, then
// leave a sub-view for the thread list. Returns true when it did
// something (so the Telegram BackButton / Escape key knows it was
// handled), false on the thread list itself (Telegram then closes the
// app, which is the native expectation).
function goBack() {
  if (isContextMenuOpen()) {
    closeContextMenu();
    haptic("selection");
    return true;
  }
  const panel = $("media-panel");
  if (mediaPanelOpen && panel && !panel.hidden) {
    mediaPanelOpen = false;
    panel.hidden = true;
    haptic("selection");
    return true;
  }
  const view = currentViewName();
  if (view === "threads") return false;
  showView("threads");
  haptic("selection");
  return true;
}

// Telegram BackButton mirrors goBack: visible on every sub-view (chat,
// approvals, secure), hidden on the thread list. Android's system back
// and Telegram's top-left back both route through this button.
function updateTelegramBackButton() {
  const tg = telegramWebApp();
  if (!tg || !tg.BackButton) return;
  try {
    const show = currentViewName() !== "threads";
    if (show) {
      if (typeof tg.BackButton.show === "function") tg.BackButton.show();
    } else if (typeof tg.BackButton.hide === "function") {
      tg.BackButton.hide();
    }
  } catch (e) {}
}

// Round B (screenshot bug 4): in a brand-new chat the header said "New
// chat" as the subtitle AND showed a "New chat" pill button — the same
// words twice, for an action that makes no sense while already in a new
// chat. Both hide while currentChat is null in the chat view, and come
// back everywhere else (thread list, real threads, after adoption).
function updateNewChatButton() {
  try {
    const inNewChat = currentViewName() === "chat" &&
      (currentChat == null || String(currentChat) === "");
    const btn = $("btn-new");
    if (btn) btn.hidden = inNewChat;
    const title = $("thread-title");
    if (title) title.hidden = inNewChat;
  } catch (e) {}
}

// Telegram MainButton is the native bottom action — it fits exactly one
// flow here: submitting the Secure credentials form. Shown only while
// that form is open, hidden everywhere else (the composer already has
// its own Send button; a MainButton there would be a second, competing
// send). The in-page Submit button stays as the fallback outside
// Telegram.
function updateTelegramMainButton() {
  const tg = telegramWebApp();
  if (!tg || !tg.MainButton) return;
  try {
    const form = $("secure-form");
    const show = currentViewName() === "secure" && !!form && !form.hidden;
    if (show) {
      if (typeof tg.MainButton.setText === "function") tg.MainButton.setText("Submit securely");
      if (typeof tg.MainButton.show === "function") tg.MainButton.show();
    } else if (typeof tg.MainButton.hide === "function") {
      tg.MainButton.hide();
    }
  } catch (e) {}
}

// One-time Telegram chrome setup: expand to full height, kill the
// swipe-down-to-close / pull-to-refresh gesture that used to yank the
// chat, paint Telegram's own header/background the app's dark colour,
// and stamp platform + colour scheme on <html> so CSS can diverge for
// iOS vs Android where it matters. All calls are feature-detected:
// old Telegram clients simply skip what they do not know.
function setupTelegramChrome() {
  const tg = telegramWebApp();
  if (tg) {
    try { if (typeof tg.ready === "function") tg.ready(); } catch (e) {}
    try { if (typeof tg.expand === "function") tg.expand(); } catch (e) {}
    try { if (typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes(); } catch (e) {}
    try { if (typeof tg.setHeaderColor === "function") tg.setHeaderColor("#0b0d10"); } catch (e) {}
    try { if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor("#0b0d10"); } catch (e) {}
    try {
      if (typeof document !== "undefined" && document.documentElement) {
        document.documentElement.setAttribute("data-platform", telegramPlatform());
        if (typeof tg.colorScheme === "string" && tg.colorScheme) {
          document.documentElement.setAttribute("data-color-scheme", tg.colorScheme);
        }
      }
    } catch (e) {}
    try {
      if (typeof tg.onEvent === "function") {
        tg.onEvent("themeChanged", function () {
          try {
            if (typeof document !== "undefined" && document.documentElement) {
              if (typeof tg.colorScheme === "string" && tg.colorScheme) {
                document.documentElement.setAttribute("data-color-scheme", tg.colorScheme);
              }
            }
            if (typeof tg.setHeaderColor === "function") tg.setHeaderColor("#0b0d10");
            if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor("#0b0d10");
          } catch (e2) {}
        });
        tg.onEvent("viewportChanged", function () {
          applyKeyboardInset();
          // Same settled-scroll reasoning as the visualViewport handler
          // above: viewportChanged fires at keyboard-animation start,
          // before the composer's 200ms padding transition lands.
          try { if (pinToBottom && !$("view-chat").hidden) scrollToBottomSettled(); } catch (e2) {}
        });
      }
    } catch (e) {}
    try {
      if (tg.BackButton && typeof tg.BackButton.onClick === "function" && !telegramBackHandlerWired) {
        telegramBackHandlerWired = true;
        tg.BackButton.onClick(function () { goBack(); });
      }
    } catch (e) {}
    try {
      if (tg.MainButton && typeof tg.MainButton.onClick === "function" && !telegramMainHandlerWired) {
        telegramMainHandlerWired = true;
        tg.MainButton.onClick(function () {
          const form = $("secure-form");
          if (currentViewName() === "secure" && form && !form.hidden) submitSecureForm();
        });
      }
    } catch (e) {}
  }
  telegramChromeWired = true;
  try { updateTelegramBackButton(); } catch (e) {}
  try { updateTelegramMainButton(); } catch (e) {}
  try { updateNewChatButton(); } catch (e) {}
}

let initDataRaw = "";
let approvalsCount = 0;
let secureRequests = [];
let secureSelected = null;
// Round B: in-flight guard for the Secure submit — the in-page button is
// disabled during the fetch, but the Telegram MainButton has no disabled
// state, so a double-tap on it used to fire two submits.
let secureSubmitting = false;

let streamBubbleEl = null;
let streamTextEl = null;
let streamTextNode = null;

// Bug 2/3 fix round (Nov 30): iMessage-style bubbles + long-press menu.
// typingBubbleEl = the three-dot "X is typing" bubble shown while a reply
// is being generated — it stays up for the whole wait, until the first
// real content chunk arrives (see createStreamingBubble).
let typingBubbleEl = null;
let ctxMenuEl = null;
let ctxMenuTarget = null;
let ctxMenuOutsideHandler = null;
let longPressFired = false;
const LONG_PRESS_MS = 500;
const REACTION_EMOJIS = ["❤️", "👍", "😂", "😮", "😢", "🔥"];
const REACTIONS_STORAGE_KEY = "muse:miniapp:reactions:v1";

let mediaRecorder = null;
let voiceChunks = [];
let voiceStream = null;
let voiceTimer = null;
let voiceSeconds = 0;
let voiceRecording = false;

// Bot slugs -> display names. Loaded from /tg-app/bots.json (served from
// the server-side BOTS_JSON registry; see bots.example.json). Defaults to
// a single example bot when the list cannot be loaded; configure your own
// bots in BOTS_JSON instead of editing this map.
let BOT_NAMES = {
  "example-bot": "Example Bot"
};

async function loadBotNames() {
  try {
    const res = await fetch("/tg-app/bots.json", { cache: "no-store" });
    if (!res || !res.ok) return;
    const data = await res.json();
    const bots = (data && data.bots) || data || {};
    const names = {};
    Object.keys(bots).forEach(function (slug) {
      const entry = bots[slug] || {};
      const display = (typeof entry === "string")
        ? entry
        : (entry.display_name || entry.name || slug);
      if (slug && slug.charAt(0) !== "_" && display) names[slug] = String(display);
    });
    if (Object.keys(names).length > 0) BOT_NAMES = names;
  } catch (e) { /* keep the default map */ }
}

function $(id) {
  return document.getElementById(id);
}

function enc(v) {
  return encodeURIComponent(v);
}

function approvalResultKind(status) {
  const s = status == null ? "" : String(status);
  if (s === "ok" || s === "expired" || s === "changed" || s === "nobutton" || s === "error") return s;
  return "error";
}

// Approval card content (2026-12-01 cards fix — the owner: "I need to see
// what I'm approving or denying"). /tg-approvals now returns
// { approval, title, details, buttons } alongside the bare card text:
// details is the full Muse request (probed from behind Review for
// grouped cards), title the one-line "what is being asked", buttons
// the enabled button labels on the card. summarizeApprovalForCard
// turns that payload into what the card renders — title, a 3-line
// preview, the full text behind a "See details" toggle, and whether
// an Always option even exists on this card (grouped review offers
// Allow once + Deny only). Pure; exported for tests.
function summarizeApprovalForCard(data) {
  const approval = data && data.approval != null ? String(data.approval) : "";
  const details = data && data.details != null ? String(data.details) : "";
  const title = (data && data.title) ? String(data.title) : (approval.split("\n")[0] || "");
  const buttons = Array.isArray(data && data.buttons) ? data.buttons.map(String) : [];
  const full = details || approval;
  const lines = full.split("\n").map(function (l) { return l.trim(); }).filter(Boolean);
  const preview = lines.slice(0, 3).join("\n");
  const needsExpand = full.length > 300 || lines.length > 3;
  const kinds = buttons.map(normalizeApprovalDecision);
  // No button list (old server): assume all options exist, never
  // disable a button on missing data.
  const alwaysAvailable = buttons.length === 0 || kinds.indexOf("approve_always") !== -1;
  const isReviewSummary = !details && /tasks?\s+needs?\s+review/i.test(approval);
  return {
    approval: approval,
    title: title,
    preview: preview,
    full: full,
    hasDetails: !!details,
    needsExpand: needsExpand,
    alwaysAvailable: alwaysAvailable,
    isReviewSummary: isReviewSummary
  };
}

// Canonical approval decisions (2026-11-30 wording fix): the Muse card
// does not always say "Approve / Always approve" — it also says "Allow
// once", "Always allow", and sometimes shows only a "Review" button that
// reveals the real buttons. Any wording maps here to a canonical
// decision before it is sent, mirroring shim_decide.normalize_decision
// on the server. "review" is never a decision: it opens the card's
// Review step (handled by the driver) and still resolves to a canonical
// decision, so it normalises to null.
function normalizeApprovalDecision(raw) {
  const t = String(raw == null ? "" : raw)
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .toLowerCase()
    .replace(/[_-]+/g, " ")
    .replace(/[^a-z0-9' ]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!t) return null;
  const words = t.split(" ");
  const first = words[0];
  const has = (w) => words.indexOf(w) !== -1;
  if (first === "review" || ["details", "view details", "show details", "see details", "more details"].indexOf(t) !== -1) return null;
  if (
    ["deny", "decline", "reject", "refuse"].indexOf(first) !== -1 ||
    ["don't allow", "dont allow", "do not allow", "never allow",
     "don't approve", "do not approve", "never approve",
     "no", "no thanks", "not now"].indexOf(t) !== -1 ||
    t.indexOf("don't allow") === 0 || t.indexOf("do not allow") === 0 ||
    t.indexOf("never allow") === 0
  ) return "deny";
  if ((has("always") || has("forever")) && (has("allow") || has("approve"))) return "approve_always";
  if (t === "always") return "approve_always";
  if (
    ["approve", "allow", "confirm", "yes", "continue", "ok"].indexOf(first) !== -1 ||
    ["once", "just once", "this once", "one time"].indexOf(t) !== -1
  ) return "approve_once";
  return null;
}

function escapeHtmlText(s) {
  return String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function stripRelativeTimeSuffix(raw) {
  // Title bug (2026-12-01): the Muse sidebar appends a volatile
  // last-active relative time to the row text ("Telegram 14h",
  // "Main chat just now", "Project Alpha – Tasks 21h"),
  // and the driver used to glue it onto the title. A relative time
  // must never be (part of) a displayed title or a restore target.
  // Same rule as cleanThreadTitle in muse-driver.mjs and
  // _strip_relative_time in tg_stream.py — keep the three in sync.
  // Bare dates ("Dec 1") are deliberately NOT stripped: no evidence
  // the sidebar renders them, and a real title could end in a date.
  let t = String(raw == null ? "" : raw);
  for (let i = 0; i < 3; i++) {
    const next = t.replace(/(?:^|\s+)(?:just now|\d+\s*(?:s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hrs|hour|hours|d|day|days|w|wk|wks|week|weeks|mo|mos|month|months|y|yr|yrs|year|years)|Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|\d{1,2}:\d{2}\s*(?:[AP]M)?)\s*$/i, "").trim();
    if (next === t) break;
    t = next;
  }
  return t;
}

// Two titles name the same thread when they match after stripping a
// stale relative-time suffix — so a target persisted as "Telegram 14h"
// still finds the live thread "Telegram". Empty-after-strip never
// matches (a bare time is not a thread name).
function sameThreadTitle(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  if (a === b) return true;
  const ca = stripRelativeTimeSuffix(a);
  const cb = stripRelativeTimeSuffix(b);
  return ca !== "" && ca === cb;
}

function threadTitleOf(chat) {
  if (chat == null) return "Chat";
  const raw = chat.title || chat.name || String(chat.id ?? "Chat");
  const clean = stripRelativeTimeSuffix(raw);
  // A title that was only a time ("14h") is no name at all — never
  // show the time as the title; fall back to an explicit placeholder
  // (a prompt-derived title is used for new chats at adoption time).
  return clean !== "" ? clean : "Untitled chat";
}

function mediaBasename(filePath) {
  const s = filePath == null ? "" : String(filePath);
  const idx = s.lastIndexOf("/");
  return idx >= 0 ? s.slice(idx + 1) : s;
}

function isAudioUrl(url) {
  if (typeof url !== "string" || url === "") return false;
  try {
    let s = url;
    const q = s.indexOf("?");
    if (q >= 0) s = s.slice(0, q);
    const h = s.indexOf("#");
    if (h >= 0) s = s.slice(0, h);
    try {
      const u = new URL(s, "http://localhost/");
      s = u.pathname;
    } catch (e) {}
    const lower = String(s).toLowerCase();
    return lower.endsWith(".ogg") || lower.endsWith(".opus") || lower.endsWith(".mp3") ||
      lower.endsWith(".m4a") || lower.endsWith(".wav");
  } catch (e) {
    return false;
  }
}

function isImageUrl(url) {
  if (typeof url !== "string" || !url) return false;
  if (url.startsWith("blob:")) return true;
  try {
    const u = new URL(url, "http://localhost/");
    return /\.(png|jpe?g|gif|webp|avif|bmp)$/i.test(u.pathname) ||
      /attachment|image|photo|screenshot/i.test(u.pathname);
  } catch (e) { return false; }
}
function attachmentProxyUrl(url) {
  return "/tg-attachment?token=" + enc(sessionToken) + "&bot=" + enc(bot || bootBot()) + "&url=" + enc(url);
}
function friendlyMediaLabel(url) {
  const name = shortFilename(url);
  // Dead UUID labels must never render (live bug 2026-12-22).
  if (/^[0-9a-f]{8}-[0-9a-f-]{27,}$/i.test(name) || !name) return "Attachment";
  return name;
}

// Fold-in round, Bug 3: classify a URL for native routing (telegram /
// external link / invalid) so the WebView never navigates away.
function routeExternalUrl(url) {
  if (typeof url !== "string" || url.trim() === "") return { kind: "invalid", url: String(url) };
  const base = (typeof location !== "undefined" && location && location.href) ? location.href : "http://localhost/";
  let parsed;
  try {
    parsed = new URL(url, base);
  } catch (e) {
    return { kind: "invalid", url: String(url) };
  }
  const proto = String(parsed.protocol || "").toLowerCase();
  if (proto !== "http:" && proto !== "https:") {
    return { kind: "invalid", url: String(url) };
  }
  const host = String(parsed.hostname || "").toLowerCase();
  if (host === "t.me" || host === "telegram.me") {
    return { kind: "telegram", url: parsed.href };
  }
  return { kind: "link", url: parsed.href };
}

// Fold-in round, Bug 3: open a URL through Telegram's native handlers
// (openTelegramLink for t.me links, openLink for everything else, which
// opens Telegram's in-app browser — there is no native image-viewer API
// in telegram-web-app.js). Fallback outside Telegram: a new browser tab.
// Never assigns location.href.
function openExternalLink(url) {
  const route = routeExternalUrl(url);
  if (route.kind === "invalid") return false;
  const tg = window.Telegram && window.Telegram.WebApp;
  if (route.kind === "telegram" && tg && typeof tg.openTelegramLink === "function") {
    try {
      tg.openTelegramLink(route.url);
      return true;
    } catch (e) {}
  }
  if (tg && typeof tg.openLink === "function") {
    try {
      tg.openLink(route.url);
      return true;
    } catch (e) {}
  }
  try {
    window.open(route.url, "_blank", "noopener");
    return true;
  } catch (e) {
    return false;
  }
}

function voiceNotePrompt(transcript) {
  return "[voice note] " + String(transcript == null ? "" : transcript);
}

function truncateForSpeech(text) {
  return String(text == null ? "" : text).slice(0, 1500);
}

function streamUrl(base, token, streamId, lastSeq) {
  return String(base) + "/tg-stream?token=" + encodeURIComponent(token) +
    "&stream_id=" + encodeURIComponent(streamId) + "&last_seq=" + lastSeq;
}

function deepLinkTarget(searchString, startParam) {
  // M2: a bare digits-only deep link is a sidebar index, not a thread
  // address — indexes shift as threads reorder, so refuse it outright.
  function clean(raw) {
    if (raw === null || raw === undefined || String(raw) === "") return null;
    if (/^\d+$/.test(String(raw))) return null;
    return String(raw);
  }
  let chat = null;
  try {
    const params = new URLSearchParams(searchString == null ? "" : String(searchString));
    chat = clean(params.get("chat"));
  } catch (e) {
    chat = null;
  }
  if (chat !== null) return chat;
  if (startParam != null && String(startParam).startsWith("chat_")) {
    const rest = String(startParam).slice(5);
    try {
      return clean(decodeURIComponent(rest));
    } catch (e) {
      return null;
    }
  }
  return null;
}

// Fix round, Bug 4: durable outbox for sent messages.
//
// Root cause of the lost message: handleSend rendered the sent message as a
// DOM-only "optimistic" bubble (dataset.optimistic=1, module-level refs).
// Nothing ever wrote it to threadCache or storage, and every reopen path
// (openThread replaceChildren, renderCachedMessages replaceChildren, the
// refreshCurrentThread full reload) wipes the DOM. finalizeTurn then
// deleted the optimistic flag without any server confirmation, so even a
// bubble that survived in-DOM became indistinguishable from a confirmed
// message while still existing nowhere else. The failure paths made it
// worse: they stamped "Failed to send", nulled the refs, and offered no
// retry — the bubble stayed in the DOM until the next reopen deleted it.
//
// Fix: a send is persisted to localStorage FIRST (synchronous, before any
// fetch), mirrored to Telegram CloudStorage, and rendered from that record.
// The record is retired only when a /tg-chat re-read echoes the same user
// text in the same thread. Failed sends stay as Failed + Retry.
const PENDING_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const PENDING_MAX = 20;
const PENDING_STALE_SENDING_MS = 10 * 60 * 1000;

function pendingStoreKey() {
  return "muse:pending:" + String(bot || "");
}

// Truncate the outbox to PENDING_MAX without ever dropping an unsent
// record while a sent one can go first: a dropped "sending"/"failed"
// record is a lost message with no retry path; a dropped "sent" record
// is only a missing optimistic bubble (server history has the message).
function trimPending(list) {
  const arr = Array.isArray(list) ? list.slice() : [];
  while (arr.length > PENDING_MAX) {
    let idx = -1;
    for (let i = 0; i < arr.length; i++) {
      if (arr[i] && arr[i].status === "sent") { idx = i; break; }
    }
    if (idx === -1) {
      for (let i = 0; i < arr.length; i++) {
        if (arr[i] && arr[i].status === "failed") { idx = i; break; }
      }
    }
    arr.splice(idx === -1 ? 0 : idx, 1);
  }
  return arr;
}

function readPendingSync() {
  let list = [];
  try {
    const raw = localStorage.getItem(pendingStoreKey());
    if (typeof raw === "string" && raw !== "") {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) list = parsed;
    }
  } catch (e) { list = []; }
  const now = Date.now();
  const kept = [];
  for (let i = 0; i < list.length; i++) {
    const r = list[i];
    if (!r || typeof r.id !== "string" || typeof r.text !== "string") continue;
    if (typeof r.ts === "number" && now - r.ts > PENDING_TTL_MS) continue;
    if (r.status !== "sending" && r.status !== "sent" && r.status !== "failed") r.status = "sent";
    kept.push(r);
  }
  return trimPending(kept);
}

function writePendingSync(list) {
  const arr = trimPending(list);
  let persisted = true;
  try { localStorage.setItem(pendingStoreKey(), JSON.stringify(arr)); }
  catch (e) {
    // Storage full/blocked: the outbox record is NOT durable. Say so
    // (return value + console) instead of pretending the send is safe;
    // the CloudStorage mirror below is then the only copy.
    persisted = false;
    try { console.warn("[miniapp] outbox persist failed", e && e.name); } catch (e2) {}
  }
  // Async CloudStorage mirror (best effort; localStorage is the source of
  // truth for the synchronous render paths). cloudSet falls back to
  // localStorage itself, so this never loses the record.
  try { cloudSet(pendingStoreKey(), JSON.stringify(arr)); } catch (e) {}
  return persisted;
}

function upsertPending(rec) {
  const list = readPendingSync();
  let found = false;
  for (let i = 0; i < list.length; i++) {
    if (list[i] && list[i].id === rec.id) { list[i] = rec; found = true; break; }
  }
  if (!found) list.push(rec);
  writePendingSync(list);
  return rec;
}

function getPending(id) {
  const list = readPendingSync();
  for (let i = 0; i < list.length; i++) {
    if (list[i] && list[i].id === id) return list[i];
  }
  return null;
}

function removePending(id) {
  const list = readPendingSync();
  let changed = false;
  const kept = [];
  for (let i = 0; i < list.length; i++) {
    if (list[i] && list[i].id === id) { changed = true; continue; }
    kept.push(list[i]);
  }
  if (changed) writePendingSync(kept);
  return changed;
}

function markPendingStatus(id, status) {
  const rec = getPending(id);
  if (!rec) return null;
  rec.status = status;
  upsertPending(rec);
  return rec;
}

function newPendingId() {
  pendingSeq += 1;
  return "p" + Date.now().toString(36) + "-" + pendingSeq + "-" + Math.floor(Math.random() * 1e9).toString(36);
}

// Pending records for one thread. thread === null means "new thread, not
// adopted yet" — those only render in the new-chat view / after adoption
// migrates them (see adoptCurrentThreadIdentity).
function pendingForThread(target) {
  const list = readPendingSync();
  const out = [];
  for (let i = 0; i < list.length; i++) {
    const r = list[i];
    if (!r) continue;
    if (target == null) { if (r.thread == null) out.push(r); }
    else if (r.thread != null && String(r.thread) === String(target)) out.push(r);
  }
  return out;
}

// Text join between an outbox record and server history: the shim gives
// server messages no client id, so exact trimmed text is the only join.
function pendingEchoed(rec, messages) {
  if (!rec || !Array.isArray(messages)) return false;
  // Count-based, not presence-based: sending "ok" in a thread that
  // already contains an old "ok" must not retire the new record
  // against the old message (record deleted, then a failed send is
  // lost with no retry). echoBaseline is how many identical user
  // messages were already rendered when the send started; the server
  // list must contain MORE than that for this send to have landed.
  const baseline = (typeof rec.echoBaseline === "number" && rec.echoBaseline > 0)
    ? rec.echoBaseline : 0;
  let count = 0;
  for (let i = 0; i < messages.length; i++) {
    const m = messages[i];
    if (m && m.role === "user" && typeof m.text === "string" &&
        m.text.trim() === String(rec.text).trim()) count += 1;
  }
  return count > baseline;
}

function countRenderedUserText(text) {
  try {
    const container = document.getElementById("messages");
    if (!container) return 0;
    const want = String(text).trim();
    let n = 0;
    const nodes = container.querySelectorAll("[data-msg-role=\"user\"]");
    for (let i = 0; i < nodes.length; i++) {
      const d = nodes[i].dataset || {};
      if (d.pendingId) continue; // optimistic bubbles are not server echo
      if (typeof d.msgText === "string" && d.msgText.trim() === want) n += 1;
    }
    return n;
  } catch (e) { return 0; }
}

function findPendingBubble(id) {
  const container = $("messages");
  if (!container || typeof container.querySelectorAll !== "function") return null;
  try {
    const nodes = container.querySelectorAll("[data-pending-id]");
    for (let i = 0; i < nodes.length; i++) {
      if (nodes[i] && nodes[i].dataset && nodes[i].dataset.pendingId === id) return nodes[i];
    }
  } catch (e) {}
  return null;
}

function attachRetryButton(el, id) {
  if (!el) return;
  try {
    const existing = el.querySelector ? el.querySelector(".retry-btn") : null;
    if (existing) return;
  } catch (e) {}
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "retry-btn";
  btn.textContent = "Retry";
  btn.addEventListener("click", function () { haptic("impact", "light"); retryPendingSend(id); });
  el.append(btn);
}

function renderPendingBubble(rec) {
  const status = rec.status === "failed" ? "Failed to send"
    : rec.status === "sending" ? "Sending…" : "Sent";
  const bubble = renderMessage({ role: "user", text: rec.text, status: status });
  if (!bubble) return bubble;
  bubble.dataset.pendingId = rec.id;
  bubble.dataset.msgKey = "pending:" + rec.id;
  if (rec.status === "failed") {
    bubble.dataset.pendingStatus = "failed";
    attachRetryButton(bubble, rec.id);
  } else if (rec.status === "sending") {
    bubble.dataset.optimistic = "1";
  }
  // "sent" records carry no optimistic flag: refreshMessageStatuses then
  // derives Replied / Awaiting reply for them like any confirmed message.
  return bubble;
}

// Re-render this thread's unconfirmed sends at the bottom of #messages.
// Skips records already on screen (by pending id) and retires records the
// server has echoed (by text, against the supplied page and the cache).
// A "sending" record older than PENDING_STALE_SENDING_MS with no live
// stream is dead — it renders as Failed + Retry instead of "Sending…"
// forever.
function renderPendingForCurrentThread(serverMessages) {
  const container = $("messages");
  if (!container) return 0;
  const pending = pendingForThread(currentChat);
  if (pending.length === 0) return 0;
  const cacheEntry = getCachedThread(currentChat);
  const cacheMessages = cacheEntry && Array.isArray(cacheEntry.messages) ? cacheEntry.messages : [];
  const seenIds = {};
  try {
    const nodes = container.querySelectorAll("[data-pending-id]");
    for (let i = 0; i < nodes.length; i++) {
      if (nodes[i] && nodes[i].dataset && nodes[i].dataset.pendingId) seenIds[nodes[i].dataset.pendingId] = true;
    }
  } catch (e) {}
  let shown = 0;
  for (let i = 0; i < pending.length; i++) {
    const rec = pending[i];
    if (!rec || seenIds[rec.id]) continue;
    if (pendingEchoed(rec, serverMessages) || pendingEchoed(rec, cacheMessages)) {
      removePending(rec.id);
      continue;
    }
    // Round B (screenshot follow-up): a "sent" record under thread null
    // is a finished send in a new chat that was never adopted — no
    // /tg-chat re-read can ever echo it and adoption already had its
    // chance, so without this it re-renders in EVERY later new chat as
    // a stale duplicate above the new message (caught by the shot-bugs
    // suite: iOS tab's finished new-chat send reappeared in the next
    // new chat). Retire it. "sending" and "failed" records still render:
    // a mid-send close or a failed send must survive into the next new
    // chat so it can re-attach or be retried.
    // Round B (New chat, urgent 2) exception: keep the record if this
    // exact send is being rejoined RIGHT NOW — tryReattachStream set
    // activeStreamId to the stream named by the pending-adoption record
    // for the same prompt, and the rejoin view must show the sent
    // message above the streaming reply. A merely stale record has no
    // active stream, so it is still retired.
    if (currentChat == null && rec.status === "sent") {
      let rejoining = false;
      try {
        const pa = pendingAdoptionRead();
        if (pa && typeof pa.prompt === "string" && activeStreamId && pa.stream_id &&
            String(pa.stream_id) === String(activeStreamId) &&
            String(rec.text || "").trim() === pa.prompt.trim()) rejoining = true;
      } catch (e) {}
      if (!rejoining) {
        removePending(rec.id);
        continue;
      }
    }
    if (rec.status === "sending" && !streaming &&
        typeof rec.ts === "number" && Date.now() - rec.ts > PENDING_STALE_SENDING_MS) {
      markPendingStatus(rec.id, "failed");
      rec.status = "failed";
    }
    const bubble = renderPendingBubble(rec);
    if (bubble) { container.append(bubble); shown += 1; }
  }
  return shown;
}

// Retire pending records confirmed by a /tg-chat re-read. A record echoed
// in `messages` but filtered out of `rendered` (delta dedup treats the
// optimistic bubble's text as already seen) must NOT lose its bubble: the
// server copy was never painted, so the bubble stays, de-flagged, as the
// visible copy until the next full render paints the cached server copy.
function confirmPendingFromMessages(messages, rendered) {
  try {
    const pending = pendingForThread(currentChat);
    for (let i = 0; i < pending.length; i++) {
      const rec = pending[i];
      if (!pendingEchoed(rec, messages)) continue;
      removePending(rec.id);
      const bubble = findPendingBubble(rec.id);
      const inRender = pendingEchoed(rec, rendered);
      if (bubble) {
        if (inRender) {
          try { bubble.remove(); } catch (e) {}
        } else {
          try { delete bubble.dataset.optimistic; } catch (e) {}
        }
      }
      if (optimisticBubbleEl && optimisticBubbleEl.dataset && optimisticBubbleEl.dataset.pendingId === rec.id) {
        optimisticBubbleEl = null;
        optimisticText = null;
      }
    }
  } catch (e) {}
  // Legacy fallback: an optimistic bubble with no pending record (pre-fix
  // sends) still dedupes by text, same render-aware rule.
  if (optimisticBubbleEl && optimisticText != null &&
      !(optimisticBubbleEl.dataset && optimisticBubbleEl.dataset.pendingId)) {
    const landed = Array.isArray(messages) && messages.some(function (m) {
      return m && typeof m.text === "string" && m.text.trim() === String(optimisticText).trim();
    });
    if (landed) {
      const inRender = Array.isArray(rendered) && rendered.some(function (m) {
        return m && typeof m.text === "string" && m.text.trim() === String(optimisticText).trim();
      });
      if (inRender) {
        try { optimisticBubbleEl.remove(); } catch (e) {}
      } else {
        try { delete optimisticBubbleEl.dataset.optimistic; } catch (e) {}
      }
      optimisticBubbleEl = null;
      optimisticText = null;
    }
  }
}

function failPendingSend(id, label) {
  if (!id) return;
  markPendingStatus(id, "failed");
  const bubble = findPendingBubble(id) || optimisticBubbleEl;
  if (bubble) {
    bubble.dataset.pendingStatus = "failed";
    try { delete bubble.dataset.optimistic; } catch (e) {}
    setBubbleStatus(bubble, label || "Failed to send");
    attachRetryButton(bubble, id);
  }
  if (optimisticBubbleEl && optimisticBubbleEl.dataset && optimisticBubbleEl.dataset.pendingId === id) {
    optimisticBubbleEl = null;
    optimisticText = null;
  }
}

async function retryPendingSend(id) {
  // Round B: a tap on Retry while a reply is streaming used to return
  // false with no feedback at all — the button looked dead.
  if (streaming) { showToast("Wait for the current reply to finish, then retry"); return false; }
  const rec = getPending(id);
  if (!rec || rec.status !== "failed") return false;
  if (rec.thread != null && String(rec.thread) !== String(currentChat)) {
    showToast("Open that chat to retry this message");
    return false;
  }
  if (rec.thread == null && currentChat != null && !pendingNewThread) {
    showToast("Open a new chat to retry this message");
    return false;
  }
  markPendingStatus(id, "sending");
  const bubble = findPendingBubble(id);
  if (bubble) {
    try {
      const rb = bubble.querySelector ? bubble.querySelector(".retry-btn") : null;
      if (rb) rb.remove();
    } catch (e) {}
    try { delete bubble.dataset.pendingStatus; } catch (e) {}
    bubble.dataset.optimistic = "1";
    setBubbleStatus(bubble, "Sending…");
  }
  await handleSend(rec.text, { pendingId: id });
  return true;
}

// Fold-in round, Bug 2: pure merge helper — dedupes incoming history
// against what we already hold so the client cache can accumulate pages
// without duplicates.
function mergeMessagesByKey(existing, incoming) {
  const base = Array.isArray(existing) ? existing : [];
  const add = Array.isArray(incoming) ? incoming : [];
  const seenKeys = {};
  const seenSigs = {};
  function sigOf(m) {
    const role = m && typeof m.role === "string" ? m.role : "";
    const text = m && typeof m.text === "string" ? m.text : "";
    // Round B: trimmed, like dedupeAgainstDom and pendingEchoed — a
    // trailing-whitespace variant of a message already held is the same
    // message, not a second copy.
    // r4: two genuinely distinct messages can share role+text ("ok"
    // twice), and server messages carry no key, so a bare text sig
    // collapses real repeats. Include the server timestamp when
    // present, so only same-time repeats collapse. Messages without
    // ts keep the old behaviour (dedupeAgainstDom shares the same
    // limitation — it reads sigs off DOM nodes, which carry no ts).
    const ts = m && m.ts != null ? String(m.ts) : "";
    return role + "\u0000" + text.trim() + "\u0000" + ts;
  }
  for (let i = 0; i < base.length; i++) {
    const m = base[i];
    if (m && typeof m.key === "string" && m.key !== "") seenKeys[m.key] = true;
    seenSigs[sigOf(m)] = true;
  }
  const added = [];
  for (let i = 0; i < add.length; i++) {
    const m = add[i];
    if (m && typeof m.key === "string" && m.key !== "") {
      if (seenKeys[m.key]) continue;
    } else if (seenSigs[sigOf(m)]) {
      continue;
    }
    added.push(m);
  }
  return { merged: base.concat(added), added: added };
}


// Stale-paint fix: monotonic merge. A stale /tg-chat payload must never
// delete messages the client already holds (streamed reply, optimistic
// send confirmed locally, newer cached page). Identity is key when both
// sides have one, else role+trimmed text (+ts when both carry it, so
// legitimate repeats survive count-based). Ordering: matched anchors
// partition both lists; segments between anchors keep local extras in
// place (U1 A1 U2 A2 merged with stale [U1,U2] stays U1 A1 U2 A2,
// never U1 U2 A1 A2). Tradeoff, deliberate: without a server seq /
// tombstones a truly deleted message can survive a merge; losing a
// live reply (phone proof) is the worse failure.
function _msgSameIdentity(a, b) {
  if (!a || !b) return false;
  const ak = typeof a.key === "string" && a.key !== "" ? a.key : null;
  const bk = typeof b.key === "string" && b.key !== "" ? b.key : null;
  if (ak && bk) return ak === bk;
  const ar = typeof a.role === "string" ? a.role : "";
  const br = typeof b.role === "string" ? b.role : "";
  if (ar !== br) return false;
  const at = typeof a.text === "string" ? a.text.trim() : "";
  const bt = typeof b.text === "string" ? b.text.trim() : "";
  if (at !== bt) return false;
  if (a.ts != null && b.ts != null && String(a.ts) !== String(b.ts)) return false;
  return true;
}
function mergeMonotonicMessages(local, incoming) {
  const loc = Array.isArray(local) ? local : [];
  const inc = Array.isArray(incoming) ? incoming : [];
  if (loc.length === 0) return inc.slice();
  if (inc.length === 0) return loc.slice();
  // Greedy in-order anchor matching (count-based for repeats).
  const anchors = [];
  let li = 0;
  for (let ii = 0; ii < inc.length; ii++) {
    let found = -1;
    for (let j = li; j < loc.length; j++) {
      if (_msgSameIdentity(loc[j], inc[ii])) { found = j; break; }
    }
    if (found >= 0) { anchors.push([found, ii]); li = found + 1; }
  }
  if (anchors.length === 0) {
    // No overlap: incoming is a different/older window. Keep local
    // (newer on screen) and append only incoming items not held.
    return mergeMessagesByKey(loc, inc).merged;
  }
  const out = [];
  let prevL = -1, prevI = -1;
  for (let a = 0; a <= anchors.length; a++) {
    const curL = a < anchors.length ? anchors[a][0] : loc.length;
    const curI = a < anchors.length ? anchors[a][1] : inc.length;
    // Segment between anchors: local extras first when they sit before
    // the anchor in local order and incoming segment is empty (stale
    // case); otherwise incoming segment, then local extras.
    const incSeg = inc.slice(prevI + 1, curI);
    const locSeg = loc.slice(prevL + 1, curL);
    if (incSeg.length === 0) {
      for (const m of locSeg) out.push(m);
    } else {
      for (const m of incSeg) out.push(m);
      for (const m of locSeg) {
        if (!incSeg.some(function (x) { return _msgSameIdentity(x, m); })) out.push(m);
      }
    }
    if (a < anchors.length) out.push(inc[curI]); // server copy wins at anchor
    prevL = curL; prevI = curI;
  }
  return out;
}
// Snapshot messages currently on screen (incl. streamed bubble, whose
// text lives in .msg-text, not dataset). Pending outbox bubbles are
// excluded: renderPendingForCurrentThread owns them.
function domMessagesSnapshot(container) {
  const out = [];
  if (!container || typeof container.querySelectorAll !== "function") return out;
  try {
    const nodes = container.querySelectorAll(".msg");
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      const d = (el && el.dataset) || {};
      if (typeof d.msgKey === "string" && d.msgKey.indexOf("pending:") === 0) continue;
      let text = typeof d.msgText === "string" ? d.msgText : "";
      if (text === "" && el && typeof el.querySelector === "function") {
        const t = el.querySelector(".msg-text");
        if (t) text = t.textContent || "";
      }
      if (!text || !text.trim()) continue;
      const m = { role: typeof d.msgRole === "string" && d.msgRole !== "" ? d.msgRole : "assistant", text: text };
      if (typeof d.msgKey === "string" && d.msgKey !== "") m.key = d.msgKey;
      if (typeof d.msgTs === "string" && d.msgTs !== "") m.ts = d.msgTs;
      out.push(m);
    }
  } catch (e) {}
  return out;
}

const THREAD_CACHE_MAX = 10;
const THREAD_CACHE_TTL_MS = 30 * 60 * 1000;

// Fold-in round, Bug 2: writes a fetched page into the per-thread cache
// so a later switch can render instantly without touching the network.
function cacheThread(target, messages, data) {
  const k = threadCacheKey(target, data);
  let entry = threadCache[k];
  if (!entry) {
    entry = { messages: [], count: null, atTop: false, threadUrl: null, updatedAt: 0 };
    threadCache[k] = entry;
  }
  const res = mergeMessagesByKey(entry.messages, messages);
  entry.messages = res.merged;
  // r4: remember the bare-title target this thread was opened under, so
  // resolveCachedThread can find this URL-keyed entry from a bare title
  // (the key itself is a URL, which a title can never equal).
  if (typeof target === "string" && target.indexOf("://") === -1 && !target.startsWith("http")) {
    entry.title = target;
  }
  if (data && typeof data === "object") {
    if (typeof data.count === "number") entry.count = data.count;
    // Monotonic: once the beginning is reached it stays reached — a later
    // delta page reporting atTop false must not un-complete the cache.
    if (data.atTop === true) entry.atTop = true;
    if (typeof data.threadUrl === "string" && data.threadUrl !== "") entry.threadUrl = data.threadUrl;
  }
  entry.updatedAt = Date.now();
  // Bridge Fix 1: drop any other keyed entry for this same threadUrl, so a
  // stale title-keyed copy cannot diverge from the URL-keyed one.
  if (entry.threadUrl) {
    for (const key in threadCache) {
      if (key === k) continue;
      const other = threadCache[key];
      if (other && typeof other.threadUrl === "string" && other.threadUrl !== "" && other.threadUrl === entry.threadUrl) {
        delete threadCache[key];
        try { removePersistedThread(key); } catch (e) {}
      }
    }
  }
  // r4: also drop the copy previously cached under this same thread's
  // bare-title target (cached before its URL was known) — the URL-keyed
  // loop above cannot see it, because its threadUrl is still null, so
  // without this the stale title-keyed copy survives and direct
  // getCachedThread(target) keeps returning it instead of this entry.
  if (entry.threadUrl && String(target) !== k && threadCache[String(target)]) {
    delete threadCache[String(target)];
    try { removePersistedThread(String(target)); } catch (e) {}
  }
  // r7: write-through to the durable cache so the next open paints instantly.
  try { persistThreadEntry(k, entry); } catch (e) {}
  while (Object.keys(threadCache).length > THREAD_CACHE_MAX) {
    let oldestKey = null;
    let oldestUpdatedAt = Infinity;
    for (const key in threadCache) {
      if (key === k) continue;
      const candidate = threadCache[key];
      if (candidate && typeof candidate.updatedAt === "number" && candidate.updatedAt < oldestUpdatedAt) {
        oldestUpdatedAt = candidate.updatedAt;
        oldestKey = key;
      }
    }
    if (oldestKey === null) break;
    delete threadCache[oldestKey];
    // r7: eviction drops the durable copy too, or the next open reloads it.
    try { removePersistedThread(oldestKey); } catch (e) {}
  }
  return entry;
}

// Fold-in round, Bug 2: cache lookup used by the instant-switch path.
// Bridge Fix 1: key the cache by the server-issued threadUrl when known,
// so two chats with the same title can no longer collide. Falls back to
// the target (title) only when no URL exists.
function threadCacheKey(target, data) {
  if (data && typeof data === "object" && typeof data.threadUrl === "string" && data.threadUrl !== "") {
    return data.threadUrl;
  }
  return String(target);
}

function getCachedThread(target) {
  const key = String(target);
  let entry = threadCache[key];
  // Bridge Fix 1: a URL-shaped target also matches an entry stored under
  // its bare title before the URL was known.
  if (!entry && (key.startsWith("http") || key.indexOf("://") !== -1)) {
    for (const k in threadCache) {
      const cand = threadCache[k];
      if (cand && typeof cand.threadUrl === "string" && cand.threadUrl !== "" && cand.threadUrl === key) {
        entry = cand;
        break;
      }
    }
  }
  if (!entry) return null;
  // Stale-while-revalidate: the durable cache lives 24h, so a thread
  // fetched >30min ago must still paint instantly and reconcile in the
  // background. Deleting it here made every return after half an hour
  // a full cold driver read. Only the 24h persist TTL evicts.
  entry.stale = Date.now() - entry.updatedAt > THREAD_CACHE_TTL_MS;
  if (Date.now() - entry.updatedAt > PERSIST_CACHE_TTL_MS) {
    delete threadCache[key];
    try { removePersistedThread(key); } catch (e) {}
    if (entry.threadUrl) {
      for (const k in threadCache) {
        const cand = threadCache[k];
        if (k !== key && cand && typeof cand.threadUrl === "string" && cand.threadUrl !== "" && cand.threadUrl === entry.threadUrl) {
          delete threadCache[k];
          try { removePersistedThread(k); } catch (e) {}
        }
      }
    }
    return null;
  }
  // Bridge Fix 1: never return an entry whose threadUrl differs from a
  // URL-shaped target — that would be another thread's messages.
  if (key.startsWith("http") || key.indexOf("://") !== -1) {
    if (typeof entry.threadUrl === "string" && entry.threadUrl !== "" && entry.threadUrl !== key) {
      return null;
    }
  }
  return entry;
}

// Fold-in round, Bug 2: whether a cached thread already holds full
// history. Round 2: nothing auto-pages to full history any more —
// prefetchNeighbours still uses this to skip re-prefetching a complete
// thread. Older history always loads on demand.
function isCacheComplete(entry) {
  if (!entry) return false;
  if (entry.atTop === true) return true;
  if (typeof entry.count === "number" && Array.isArray(entry.messages) && entry.messages.length >= entry.count) return true;
  return false;
}

// --- Perf r7: durable (localStorage) cache --------------------------------
// threadCache above is memory-only, so every reopen re-paid the full
// /tg-chats + /tg-chat backend wait (~2.4 s warm, ~12 s cold). r7 persists
// the thread list and each thread's messages to localStorage (versioned
// keys, per bot) so init() can paint synchronously before any fetch, then
// refresh in the background and reconcile (see refreshThreadReplace).
// Safety rules, enforced by the reconcile/validation in init():
//  * only SERVER messages are ever persisted (cacheThread is only fed by
//    /tg-chat responses) — a failed send lives in the outbox, never in
//    the cache, so a stale paint can never show a failed send as sent;
//  * a cached paint is provisional: the background /tg-chat replace
//    refresh overwrites it wholesale on success, and init() drops it
//    (and opens the validated fallback) when the fresh list + a failed
//    refresh both say the thread is gone — a deleted/adopted thread is
//    never resurrected.
const PERSIST_CACHE_VERSION = 2;
const PERSIST_CACHE_TTL_MS = 24 * 60 * 60 * 1000;
const PERSIST_CACHE_MAX_MESSAGES = 100; // newest 100 per thread on disk; memory keeps the rest
let cachedThreadsList = null; // last persisted first-page list, if any
let cachedThreadsTotal = 0;
let lastReplaceRefreshOk = null; // set by openThread's cached-path replace refresh; init() validates against it

function persistThreadsKey(botName) {
  return "muse:cache:v" + PERSIST_CACHE_VERSION + ":" + String(botName || "") + ":threads";
}
function persistThreadKey(botName, target) {
  return "muse:cache:v" + PERSIST_CACHE_VERSION + ":" + String(botName || "") + ":thread:" + encodeURIComponent(String(target));
}
function persistThreadPrefix(botName) {
  return "muse:cache:v" + PERSIST_CACHE_VERSION + ":" + String(botName || "") + ":thread:";
}
function lsGetSafe(key) {
  try { return localStorage.getItem(key); } catch (e) { return null; }
}
function lsSetSafe(key, value) {
  try { localStorage.setItem(key, value); return true; } catch (e) { return false; }
}
function lsRemoveSafe(key) {
  try { localStorage.removeItem(key); } catch (e) {}
}
// Bot for the boot-time cache load: init() has not run yet, so read the
// ?bot= param straight from the URL. Returns "" when unknown.
function bootBot() {
  try {
    const q = new URLSearchParams((typeof location !== "undefined" && location.search) || "");
    return q.get("bot") || "";
  } catch (e) { return ""; }
}
function persistThreadEntry(target, entry) {
  if (!entry || !Array.isArray(entry.messages)) return;
  const b = bot || bootBot();
  if (!b) return;
  const msgs = entry.messages.slice(-PERSIST_CACHE_MAX_MESSAGES);
  lsSetSafe(persistThreadKey(b, target), JSON.stringify({
    v: PERSIST_CACHE_VERSION, bot: b, target: String(target),
    messages: msgs, count: entry.count, atTop: entry.atTop, title: entry.title || null,
    threadUrl: entry.threadUrl || null, savedAt: Date.now()
  }));
}
function removePersistedThread(target) {
  const b = bot || bootBot();
  if (!b) return;
  lsRemoveSafe(persistThreadKey(b, target));
  const k = String(target);
  if (threadCache[k]) delete threadCache[k];
}
function persistThreadsList(chats, total) {
  const b = bot || bootBot();
  if (!b || !Array.isArray(chats)) return;
  lsSetSafe(persistThreadsKey(b), JSON.stringify({
    v: PERSIST_CACHE_VERSION, bot: b, savedAt: Date.now(),
    total: typeof total === "number" ? total : chats.length, chats: chats
  }));
}
// Load the durable cache into memory. No DOM, no fetch — safe to run at
// script load so init() can paint from it synchronously.
function loadPersistedCache() {
  const b = bootBot();
  if (!b) return;
  try {
    const rawList = lsGetSafe(persistThreadsKey(b));
    if (typeof rawList === "string" && rawList !== "") {
      const parsed = JSON.parse(rawList);
      if (parsed && parsed.v === PERSIST_CACHE_VERSION && parsed.bot === b &&
          Array.isArray(parsed.chats) && typeof parsed.savedAt === "number" &&
          Date.now() - parsed.savedAt <= PERSIST_CACHE_TTL_MS) {
        cachedThreadsList = parsed.chats;
        cachedThreadsTotal = typeof parsed.total === "number" ? parsed.total : parsed.chats.length;
      }
    }
  } catch (e) {}
  try {
    const prefix = persistThreadPrefix(b);
    const keys = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (typeof k === "string" && k.indexOf(prefix) === 0) keys.push(k);
    }
    const loaded = [];
    for (let i = 0; i < keys.length; i++) {
      try {
        const parsed = JSON.parse(lsGetSafe(keys[i]) || "");
        if (!parsed || parsed.v !== PERSIST_CACHE_VERSION || parsed.bot !== b ||
            typeof parsed.target !== "string" || !Array.isArray(parsed.messages) ||
            typeof parsed.savedAt !== "number" ||
            Date.now() - parsed.savedAt > PERSIST_CACHE_TTL_MS) continue;
        const entry = {
          messages: parsed.messages, count: parsed.count, atTop: parsed.atTop === true,
          threadUrl: parsed.threadUrl || null, updatedAt: parsed.savedAt, title: parsed.title || null
        };
        threadCache[String(parsed.target)] = entry;
        loaded.push({ target: String(parsed.target), at: parsed.savedAt });
      } catch (e) {}
    }
    // Keep the memory cache within THREAD_CACHE_MAX (newest wins).
    loaded.sort(function (a, b2) { return b2.at - a.at; });
    for (let i = THREAD_CACHE_MAX; i < loaded.length; i++) {
      delete threadCache[loaded[i].target];
      lsRemoveSafe(persistThreadKey(b, loaded[i].target));
    }
  } catch (e) {}
}
// Replace a cache entry wholesale with fresh server data (reconcile path):
// merge would keep messages the server no longer returns, so a deleted
// message — or a whole stale thread — could survive the refresh.
function cacheThreadReplace(target, messages, data) {
  const k = threadCacheKey(target, data);
  // Stale-paint fix: replace is monotonic against the existing entry —
  // a stale payload overwriting the cache is how the reply stayed gone
  // on every return. DOM and cache use the same merge (one reducer).
  const existing = threadCache[k] || getCachedThread(target);
  const mergedMsgs = mergeMonotonicMessages(
    existing && Array.isArray(existing.messages) ? existing.messages : [],
    Array.isArray(messages) ? messages : []);
  const res = { merged: mergedMsgs };
  const entry = {
    messages: res.merged, count: null, atTop: false, threadUrl: null, updatedAt: Date.now()
  };
  // r4: same bare-title recording as cacheThread (see there).
  if (typeof target === "string" && target.indexOf("://") === -1 && !target.startsWith("http")) {
    entry.title = target;
  }
  if (data && typeof data === "object") {
    if (typeof data.count === "number") entry.count = data.count;
    if (data.atTop === true) entry.atTop = true;
    if (typeof data.threadUrl === "string" && data.threadUrl !== "") entry.threadUrl = data.threadUrl;
  }
  // r4: same stale bare-title-copy drop as cacheThread (see there).
  if (entry.threadUrl && String(target) !== k && threadCache[String(target)]) {
    delete threadCache[String(target)];
    try { removePersistedThread(String(target)); } catch (e) {}
  }
  // Bridge Fix 1: same stale-title-key cleanup as cacheThread.
  if (entry.threadUrl) {
    for (const key in threadCache) {
      if (key === k) continue;
      const other = threadCache[key];
      if (other && typeof other.threadUrl === "string" && other.threadUrl !== "" && other.threadUrl === entry.threadUrl) {
        delete threadCache[key];
        try { removePersistedThread(key); } catch (e) {}
      }
    }
  }
  threadCache[k] = entry;
  persistThreadEntry(k, entry);
  return entry;
}
try { loadPersistedCache(); } catch (e) {}

// Fold-in round, Bug 2: synchronous paint from the client cache — no
// await, no fetch, so a cached chat switch is instant.
function renderCachedMessages(target) {
  const entry = getCachedThread(target);
  if (!entry || !Array.isArray(entry.messages) || entry.messages.length === 0) return 0;
  // r7: a cached paint counts as loaded history for the stream re-attach
  // check (tryReattachStreamInner returns early without lastChatData),
  // so the rejoin can run concurrently with the background refresh.
  lastChatData = { messages: entry.messages, count: entry.count, atTop: entry.atTop, threadUrl: entry.threadUrl || "" };
  currentChat = target;
  // Bridge Fix 1: never set the title from a bare target (title display is
  // openThread's job); adopt the entry's server-issued URL instead.
  if (entry.threadUrl && entry.threadUrl !== "") currentThreadUrl = entry.threadUrl;
  const title = $("thread-title");
  if (title) title.textContent = currentThreadTitle;
  const container = $("messages");
  if (!container) return 0;
  container.replaceChildren();
  const frag = document.createDocumentFragment();
  // Switch paint renders only the newest ~60 bubbles; older history
  // loads via Load older. Rendering 100+ bubbles was switch jank.
  const _start = Math.max(0, entry.messages.length - 60);
  for (let i = _start; i < entry.messages.length; i++) {
    frag.append(renderMessage(entry.messages[i]));
  }
  container.append(frag);
  // Round A: day separators on the cached paint too.
  try { renderDateSeparators(); } catch (e) {}
  // Chat-switch transition (Transitions.dev panel-reveal): one fade+rise
  // on the whole panel, removed after the animation ends.
  try {
    container.classList.add("msg-switch");
    setTimeout(function () { try { container.classList.remove("msg-switch"); } catch (e2) {} }, 240);
  } catch (e) {}
  try { refreshMessageStatuses(); } catch (e) {}
  // Fix round, Bug 4: re-render this thread's unconfirmed sends (a cached
  // paint alone would drop them — the cache never held them).
  try { renderPendingForCurrentThread(entry.messages); } catch (e) {}
  // Fix round, Bug 1: settled scroll — the synchronous scroll used to run
  // before the async delta refresh prepended older history and yanked the
  // view back up. scrollToBottomPending (set by openThread) makes the
  // delta/history completion re-scroll; this covers the paint itself.
  scrollToBottomSettled();
  return entry.messages.length;
}

function lastThreadKey(botName) {
  return "muse:lastThread:" + String(botName || "");
}

function streamKey(botName) {
  return "muse:stream:" + String(botName || "");
}

// Round B (New chat, urgent 2): a thread URL is a stable identity the
// server itself issued on the SSE done event (or the stream-status
// endpoint). The sidebar rows often carry no url/id at all — only a
// title — so a saved URL can never match a row, and restore used to
// fall through to the ambient/active thread. A URL in this shape is
// trusted as a restore target even when it is not in the fresh list:
// the driver opens it by direct navigation, and openThread's failure
// fallback still applies if the thread is gone.
function isServerThreadUrl(s) {
  if (typeof s !== "string" || s === "") return false;
  return /^https:\/\/muse\.ai\/thread\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:[/?#].*)?$/i.test(s);
}

// Round B (New chat, urgent 2): the durable pending-adoption record.
// Adoption used to live or die on ONE SSE done event in ONE page
// session: if the turn finished via the status poll (finalizeTurn()
// with no event), if the app was closed mid-stream and re-attached on
// reopen (adoptThreadAfterSend is false on a fresh load), or if the
// app closed mid-adoption (persist ran after the slow /tg-chats
// lookups), the new thread was never adopted, never persisted, and
// reopening restored the old thread — the message "went nowhere".
// This record is written at send time (before any fetch), updated with
// the stream id once the turn starts, and cleared only when adoption
// succeeds. Anything that finishes a new-thread turn — the done event,
// the status poll, a re-attach, or a fresh boot — resolves through it.
const PENDING_ADOPTION_TTL_MS = 2 * 60 * 60 * 1000;
function pendingAdoptionKey() {
  return "muse:pending-adoption:" + String(bot || "");
}
function pendingAdoptionRead() {
  try {
    const raw = localStorage.getItem(pendingAdoptionKey());
    if (typeof raw !== "string" || raw === "") return null;
    const rec = JSON.parse(raw);
    if (!rec || typeof rec !== "object") return null;
    if (typeof rec.ts === "number" && Date.now() - rec.ts > PENDING_ADOPTION_TTL_MS) {
      try { localStorage.removeItem(pendingAdoptionKey()); } catch (e) {}
      return null;
    }
    return rec;
  } catch (e) { return null; }
}
function pendingAdoptionWrite(rec) {
  if (!rec || typeof rec !== "object") return;
  try { localStorage.setItem(pendingAdoptionKey(), JSON.stringify(rec)); } catch (e) {}
  try { cloudSet(pendingAdoptionKey(), JSON.stringify(rec)); } catch (e) {}
}
function pendingAdoptionClear(reason) {
  try { localStorage.removeItem(pendingAdoptionKey()); } catch (e) {}
  try { cloudRemove(pendingAdoptionKey()); } catch (e) {}
}

// threadTargetOf never returns a sidebar index (indexes shift as threads reorder; the driver resolves url, UUID, or title).
function threadTargetOf(chat) {
  if (chat && typeof chat.url === "string" && chat.url !== "") return chat.url;
  if (chat && typeof chat.id === "string" && chat.id !== "") return chat.id;
  return threadTitleOf(chat);
}

// Round 3 (Nov 30): threads-list restyle — preview / time / unread slots.
// The /tg-chats payload today carries only title/active/index/id/url
// (tg_miniapp.py proxies /v1/muse/chats): no preview, timestamp, or
// unread field exists server-side, so nothing here is invented. Preview
// and time come from, in order: (1) server fields if a future backend
// ever sends them (lastMessage/preview/last_message, updatedAt/lastTs/ts),
// (2) the client thread cache for threads already visited this session
// (last cached message text + cache updatedAt). Until either exists, the
// preview line shows the live status only — never placeholder text.
function threadPreviewOf(chat) {
  let preview = "";
  let ts = null;
  if (chat) {
    if (typeof chat.lastMessage === "string") preview = chat.lastMessage;
    else if (typeof chat.preview === "string") preview = chat.preview;
    else if (typeof chat.last_message === "string") preview = chat.last_message;
    if (typeof chat.updatedAt === "number") ts = chat.updatedAt;
    else if (typeof chat.lastTs === "number") ts = chat.lastTs;
    else if (typeof chat.ts === "number") ts = chat.ts;
  }
  if (!preview) {
    try {
      const cached = getCachedThread(threadTargetOf(chat));
      if (cached && Array.isArray(cached.messages) && cached.messages.length > 0) {
        const last = cached.messages[cached.messages.length - 1];
        if (last && typeof last.text === "string") preview = last.text;
        // Round B: the time shown is the LAST MESSAGE's time, not when
        // this client prefetched the thread — updatedAt is "when we
        // looked", which read as "just now" on every visited thread.
        if (ts == null && last && last.ts != null) {
          const n = /^\d+$/.test(String(last.ts)) ? Number(last.ts) : Date.parse(String(last.ts));
          if (isFinite(n) && n > 0) ts = n;
        }
      }
    } catch (e) {}
  }
  return { preview: String(preview || "").replace(/\s+/g, " ").trim(), ts: ts };
}

function formatThreadTime(ts) {
  if (typeof ts !== "number" || !isFinite(ts) || ts <= 0) return "";
  const d = new Date(ts);
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  if (d.toDateString() === now.toDateString()) {
    try { return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }); } catch (e) { return ""; }
  }
  if (d.getTime() >= now.getTime() - 6 * 86400000) {
    try { return d.toLocaleDateString([], { weekday: "short" }); } catch (e) { return ""; }
  }
  try { return d.toLocaleDateString([], { month: "numeric", day: "numeric", year: "2-digit" }); } catch (e) { return ""; }
}

// Defensive only: no unread field exists in the live payload today.
function threadUnreadOf(chat) {
  if (!chat) return 0;
  if (typeof chat.unreadCount === "number" && chat.unreadCount > 0) return chat.unreadCount;
  if (chat.unread === true) return 1;
  return 0;
}

// Round 3: the open indicator. Marks the row for the thread currently
// open in the chat view (currentChat). The CSS gives it an accent bar +
// tinted background + "Open" pill; the live-activity signal (chat.active)
// stays separate — a thread can be live without being open, and vice
// versa. Called after every list render and every openThread.
function markOpenThread() {
  const list = $("thread-list");
  if (!list) return;
  for (const row of list.children) {
    if (!row.classList || !row.classList.contains("thread")) continue;
    const target = row.dataset ? row.dataset.target : "";
    const isOpen = currentChat != null && String(currentChat) !== "" && String(target) === String(currentChat);
    row.classList.toggle("thread-open", !!isOpen);
    if (isOpen) row.setAttribute("aria-current", "true");
    else row.removeAttribute("aria-current");
  }
}

function resolveRestoreTarget(deepLink, saved, firstTarget) {
  if (deepLink !== null && deepLink !== undefined && String(deepLink) !== "") return deepLink;
  if (saved && typeof saved.target === "string" && saved.target !== "") return saved.target;
  return firstTarget;
}

// Fold-in round, Bug 1: "Main chat" is the pinned home thread, not a
// conversation — it must not be the default restore target.
function isHomeThreadTitle(title) {
  return String(title == null ? "" : title).trim().toLowerCase() === "main chat";
}

// Fold-in round, Bug 1: unified restore priority — deep link, then the
// ACTIVE thread (the only live-activity signal the shim returns: the
// thread currently open in the browser, where a fresh reply would land),
// then the last-read thread, then the newest conversation (first
// non-home thread in sidebar order), then chats[0]. There is no unread
// field in the shim data (fields are title/active/index/id/url; id/url
// are null live) and no "Unread updates" suffix appears in any live
// title, so no unread signal exists to read or preserve.
// Restore priority: deep link, last-read validated, active, newest non-home, first.
function findChatBySavedTarget(chats, saved) {
  if (!Array.isArray(chats) || !saved) return null;
  if (typeof saved.target === "string" && saved.target !== "") {
    for (let i = 0; i < chats.length; i++) {
      const chat = chats[i];
      if (chat && (threadTargetOf(chat) === saved.target || sameThreadTitle(threadTitleOf(chat), saved.target))) {
        return chat;
      }
    }
  }
  if (typeof saved.target === "string" && saved.target !== "") {
    for (let i = 0; i < chats.length; i++) {
      const chat = chats[i];
      if (chat && sameThreadTitle(threadTitleOf(chat), saved.target)) {
        return chat;
      }
    }
  }
  if (typeof saved.title === "string" && saved.title !== "") {
    for (let i = 0; i < chats.length; i++) {
      const chat = chats[i];
      if (chat && sameThreadTitle(threadTitleOf(chat), saved.title)) {
        return chat;
      }
    }
  }
  return null;
}

// excludeTarget (Bug-1 fallback): re-run the same priority while skipping
// one failed target. When omitted the behavior is identical to before.
// The last-resort chats[0] fallback is disabled under exclusion: chats[0]
// may be the failed target or the home thread, neither of which may be the
// fallback default.
// M1: a deep link is explicit user intent, but it is still validated
// against the fresh /tg-chats list — a stale link (renamed/deleted thread,
// or a bare index) must fall through to saved/active instead of opening
// the wrong thread. When there is no fresh list there is nothing to
// validate against, so only an explicit deep link restores; a saved
// target is never restored unvalidated.
function pickRestoreTarget(deepLink, saved, chats, excludeTarget) {
  const excluded = (typeof excludeTarget === "string" && excludeTarget !== "") ? excludeTarget : null;
  if (Array.isArray(chats)) {
    if (typeof deepLink === "string" && deepLink !== "" && (excluded === null || deepLink !== excluded)) {
      for (let i = 0; i < chats.length; i++) {
        const chat = chats[i];
        if (!chat) continue;
        if (threadTargetOf(chat) === deepLink || threadTitleOf(chat) === deepLink || sameThreadTitle(threadTitleOf(chat), deepLink)) {
          return { target: threadTargetOf(chat), title: threadTitleOf(chat) };
        }
      }
      // Deep link names no thread in the fresh list: fall through to
      // saved/active instead of restoring a stale target.
    }
    // Round B (New chat, urgent 2): a saved target that IS a server-issued
    // thread URL is trusted even when it is not in the fresh list — and it
    // is checked BEFORE the title match below. The sidebar rows often
    // carry no url/id (title only), so a URL can never match a row; but
    // findChatBySavedTarget's title loop WOULD match the row and return
    // the title as the target, demoting the stable URL to a fragile
    // title identity. The URL came from the server for this user (done
    // event or stream status), the driver opens it by direct navigation,
    // and a deleted thread fails visibly in openThread instead of
    // silently opening the wrong (old/active) thread. This sits above the
    // active fallback: the saved thread is explicit user state, the
    // active thread is whatever the browser happens to have open.
    if (saved && typeof saved.target === "string" && isServerThreadUrl(saved.target) &&
        (excluded === null || saved.target !== excluded)) {
      const rowForTitle = findChatBySavedTarget(chats, saved);
      return { target: saved.target, title: (rowForTitle && threadTitleOf(rowForTitle)) || ((typeof saved.title === "string" && saved.title !== "") ? saved.title : saved.target) };
    }
    const savedChat = findChatBySavedTarget(chats, saved);
    if (savedChat && (excluded === null || threadTargetOf(savedChat) !== excluded)) {
      return { target: threadTargetOf(savedChat), title: threadTitleOf(savedChat) };
    }
    for (let i = 0; i < chats.length; i++) {
      const chat = chats[i];
      if (chat && chat.active === true && (excluded === null || threadTargetOf(chat) !== excluded)) {
        return { target: threadTargetOf(chat), title: threadTitleOf(chat) };
      }
    }
    for (let i = 0; i < chats.length; i++) {
      const chat = chats[i];
      const title = threadTitleOf(chat);
      if (!isHomeThreadTitle(title) && (excluded === null || threadTargetOf(chat) !== excluded)) {
        return { target: threadTargetOf(chat), title: title };
      }
    }
    if (chats.length > 0 && excluded === null) {
      return { target: threadTargetOf(chats[0]), title: threadTitleOf(chats[0]) };
    }
  } else if (typeof deepLink === "string" && deepLink !== "") {
    // No fresh list to validate against: only an explicit deep link may
    // restore. A saved target without a list is unvalidated (M1) — null.
    if (excluded === null || deepLink !== excluded) {
      return { target: deepLink, title: null };
    }
  }
  return null;
}

function deriveMessageStatuses(messages) {
  const arr = Array.isArray(messages) ? messages : [];
  return arr.map(function (msg, i) {
    if (!msg || msg.role !== "user") return null;
    const later = arr.slice(i + 1);
    const replied = later.some(function (m) { return !!m && m.role === "assistant"; });
    return replied ? "Replied" : "Awaiting reply";
  });
}

// Pure paging decision (kept for compat; Round 2 deleted the auto-pager
// that used it — on-demand older loads stop on the server's atTop/count,
// plus the MAX_HISTORY_MESSAGES cap in loadChat): true when the history
// load is complete (beginning reached, empty page, count covered, or cap hit).
function historyPageDone(lastBatch, offset, count, atTop, total) {
  if (atTop === true) return true;
  if (lastBatch <= 0) return true;
  if (offset + lastBatch >= count) return true;
  if (total >= MAX_HISTORY_MESSAGES) return true;
  return false;
}

// Pure thread-match check for stream re-attach: a running turn belongs to
// this thread unless it names a different one. The stream records the target
// the send was started with (a URL, id, index, or title depending on the
// client version), while the restored thread may be addressed by a different
// form of the same thread — so the current display title counts as a match
// too. Anything unidentified on either side matches (fail open: the server
// still requires a valid session for this bot).
function streamThreadMatches(streamChat, currentChat, currentTitle) {
  if (typeof streamChat !== "string" || streamChat === "") return true;
  const targets = [];
  if (typeof currentChat === "string" && currentChat !== "") targets.push(currentChat);
  if (typeof currentTitle === "string" && currentTitle !== "") targets.push(currentTitle);
  if (targets.length === 0) return true;
  if (targets.indexOf(streamChat) !== -1) return true;
  // A stream record persisted while titles carried a volatile relative
  // time ("Telegram 14h") must still join the clean live thread.
  for (let i = 0; i < targets.length; i++) {
    if (sameThreadTitle(targets[i], streamChat)) return true;
  }
  return false;
}

function cloudGet(key) {
  return new Promise(function (resolve) {
    let settled = false;
    const done = function (v) { if (!settled) { settled = true; resolve(v); } };
    const fallback = function () { try { done(localStorage.getItem(key)); } catch (e) { done(null); } };
    try {
      const tg = window.Telegram && window.Telegram.WebApp;
      const cs = tg && tg.CloudStorage;
      if (cs && typeof cs.getItem === "function") {
        try {
          cs.getItem(key, function (err, value) {
            // A null answer must still consult localStorage: a slow client
            // may have written the record there (see cloudSet's timeout
            // fallback) while CloudStorage reports nothing.
            if (err) fallback();
            else if (value == null) fallback();
            else done(String(value));
          });
          // A client that never invokes the callback must not hang init.
          setTimeout(function () { if (!settled) fallback(); }, 3000);
          return;
        } catch (e) {}
      }
    } catch (e) {}
    fallback();
  });
}

function cloudSet(key, value) {
  return new Promise(function (resolve) {
    let settled = false;
    const done = function (v) { if (!settled) { settled = true; resolve(v); } };
    const fallback = function () { try { localStorage.setItem(key, value); done(true); } catch (e) { done(false); } };
    try {
      const tg = window.Telegram && window.Telegram.WebApp;
      const cs = tg && tg.CloudStorage;
      if (cs && typeof cs.setItem === "function") {
        try {
          cs.setItem(key, value, function (err) {
            if (err) fallback(); else done(true);
          });
          setTimeout(function () { if (!settled) fallback(); }, 3000);
          return;
        } catch (e) {}
      }
    } catch (e) {}
    fallback();
  });
}

function cloudRemove(key) {
  return new Promise(function (resolve) {
    let settled = false;
    const done = function (v) { if (!settled) { settled = true; resolve(v); } };
    const fallback = function () { try { localStorage.removeItem(key); done(true); } catch (e) { done(false); } };
    try {
      const tg = window.Telegram && window.Telegram.WebApp;
      const cs = tg && tg.CloudStorage;
      if (cs && typeof cs.removeItem === "function") {
        try {
          cs.removeItem(key, function (err) {
            if (err) fallback();
            else {
              // Also drop the localStorage mirror, or a later cloudGet
              // null-fallback would resurrect the deleted record.
              try { localStorage.removeItem(key); } catch (e2) {}
              done(true);
            }
          });
          setTimeout(function () { if (!settled) fallback(); }, 3000);
          return;
        } catch (e) {}
      }
    } catch (e) {}
    fallback();
  });
}

async function readLastThread() {
  const raw = await cloudGet(lastThreadKey(bot));
  if (typeof raw !== "string" || raw === "") return null;
  try {
    const obj = JSON.parse(raw);
    if (obj && typeof obj.target === "string" && obj.target !== "") return obj;
    return null;
  } catch (e) {
    return null;
  }
}

// r7: the two CloudStorage round-trips on the critical path (last thread
// + saved stream record) fire in parallel instead of sequentially, and
// the stream record is handed to tryReattachStreamInner so it does NOT
// re-read the same key later. Each cloudGet still falls back to its
// localStorage mirror on null/timeout, as before.
let prefetchedStreamRaw = null; // { raw, at } — consumed once by tryReattachStreamInner
async function readLastThreadAndStream() {
  const results = await Promise.all([
    cloudGet(lastThreadKey(bot)),
    cloudGet(streamKey(bot))
  ]);
  const raw = results[0];
  const streamRaw = results[1];
  if (typeof streamRaw === "string" && streamRaw !== "") {
    prefetchedStreamRaw = { raw: streamRaw, at: Date.now() };
  }
  if (typeof raw !== "string" || raw === "") return null;
  try {
    const obj = JSON.parse(raw);
    if (obj && typeof obj.target === "string" && obj.target !== "") return obj;
    return null;
  } catch (e) {
    return null;
  }
}

// r7: synchronous localStorage read of the last-thread record — the boot
// paint path. CloudStorage is async and must not gate first paint; the
// mirror is written by persistLastThread below (and cloudGet's own
// fallback consults it too), so this is the same record readLastThread
// would return, just without the round-trip.
function readLastThreadSync() {
  try {
    const raw = lsGetSafe(lastThreadKey(bot));
    if (typeof raw !== "string" || raw === "") return null;
    const obj = JSON.parse(raw);
    if (obj && typeof obj.target === "string" && obj.target !== "") return obj;
    return null;
  } catch (e) {
    return null;
  }
}

async function persistLastThread() {
  if (currentChat == null || String(currentChat) === "") return;
  const payload = JSON.stringify({
    target: currentChat,
    title: currentThreadTitle || currentChat,
    threadUrl: currentThreadUrl || null,
    ts: Date.now()
  });
  // r7: synchronous localStorage mirror FIRST — the boot paint reads this
  // without waiting on CloudStorage. cloudSet still mirrors to Telegram
  // CloudStorage as before.
  try { localStorage.setItem(lastThreadKey(bot), payload); } catch (e) {}
  try {
    await cloudSet(lastThreadKey(bot), payload);
  } catch (e) {}
}

function parseSseEvent(segment) {
  const lines = String(segment).split(/\r?\n/);
  if (lines.some(function (line) { return line.startsWith(":"); })) {
    return { kind: "ping" };
  }
  const dataLines = lines
    .filter(function (line) { return line.startsWith("data:"); })
    .map(function (line) {
      let v = line.slice(5);
      if (v.startsWith(" ")) v = v.slice(1);
      return v;
    });
  if (dataLines.length === 0) return { kind: "unknown" };
  const payload = dataLines.join("\n");
  if (payload === "[DONE]") return { kind: "done" };
  try {
    const json = JSON.parse(payload);
    if (json && typeof json === "object") {
      if (Object.prototype.hasOwnProperty.call(json, "error")) {
        return { kind: "error", seq: json.seq, error: json.error };
      }
      if (json.done === true) {
        const doneEv = { kind: "done", seq: json.seq };
        if (typeof json.new_thread_url === "string" && json.new_thread_url !== "") {
          doneEv.new_thread_url = json.new_thread_url;
        }
        return doneEv;
      }
      if (typeof json.content === "string") {
        return { kind: "content", seq: json.seq, content: json.content };
      }
    }
    return { kind: "unknown" };
  } catch (e) {
    return { kind: "unknown" };
  }
}

function extractSseEvents(text) {
  const input = text == null ? "" : String(text);
  const parts = input.split("\n\n");
  const rest = parts.pop();
  const events = [];
  for (let i = 0; i < parts.length; i++) {
    if (parts[i].trim() === "") continue;
    events.push(parseSseEvent(parts[i]));
  }
  return { events: events, rest: rest };
}

function isNearBottom() {
  const m = $("messages");
  if (!m) return true;
  return m.scrollHeight - m.scrollTop - m.clientHeight <= 120;
}

// Capture BEFORE mutating the DOM: a tall appended message makes the
// post-append distance-from-bottom exceed the near-bottom threshold,
// defeating its own autoscroll and leaving the user halfway up it.
function shouldStickToBottom() {
  return pinToBottom || isNearBottom();
}

function scrollToBottom() {
  // Round 2: this only works because #messages IS the scroll container
  // (app.css: flex + overflow-y:auto). Before that fix it was a no-op:
  // #messages had no height/overflow, the document scrolled instead, and
  // setting scrollTop on a non-scrolling element clamps to 0.
  ensureMessagesScrollListener();
  const m = $("messages");
  if (m) m.scrollTop = m.scrollHeight;
}

// Round 2: keep pinToBottom honest. Attached once to #messages; every
// scroll event (user flick, momentum, or our own programmatic set)
// re-derives the pin from where the view actually landed, so a delayed
// re-scroll can never yank a user who scrolled up to read history.
function ensureMessagesScrollListener() {
  const m = $("messages");
  if (!m || m._scrollListenerAttached) return;
  try {
    m.addEventListener("scroll", function () {
      try { pinToBottom = isNearBottom(); } catch (e) {}
    });
    m._scrollListenerAttached = true;
  } catch (e) {}
}

// Fix round, Bug 1: settled scroll for fresh opens. A single synchronous
// scrollToBottom() runs before images/fonts/layout settle (scrollHeight
// grows afterwards), so the view ended wherever the prepend left it.
// This scrolls now, on the next frame, and twice more after short delays,
// so the newest message is actually visible once layout settles.
// Round 2: calling this asserts pinning intent (pinToBottom = true), but
// every delayed fire re-checks the pin, the open generation, and the
// thread — a user who scrolled up in the meantime is never yanked back,
// and a stale timer from a previous open is dead. Delayed fires are
// scoped to the thread that was open when scheduled: switching threads
// in between cancels them.
function scrollToBottomSettled() {
  pinToBottom = true;
  scrollToBottom();
  const target = currentChat == null ? null : String(currentChat);
  const gen = scrollGen;
  function again() {
    const now = currentChat == null ? null : String(currentChat);
    if (now !== target) return;
    if (gen !== scrollGen) return;
    if (!pinToBottom) return;
    scrollToBottom();
  }
  try {
    if (typeof requestAnimationFrame === "function") requestAnimationFrame(again);
  } catch (e) {}
  setTimeout(again, 60);
  setTimeout(again, 300);
  setTimeout(again, 800);
}

function autoGrow(el) {
  if (!el) return;
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 120) + "px";
}

function showToast(text, ms) {
  if (ms == null) ms = 3500;
  const toast = $("toast");
  if (!toast) return;
  toast.textContent = text;
  toast.hidden = false;
  if (toast._timer) clearTimeout(toast._timer);
  toast._timer = setTimeout(function () {
    toast.hidden = true;
  }, ms);
}

function setStatus(text) {
  const el = $("stream-status");
  if (!el) return;
  if (text) {
    el.textContent = text;
    el.hidden = false;
  } else {
    el.textContent = "";
    el.hidden = true;
    // Round B: the retry tap handler and its look belong to the failed
    // state only — a stale onclick on a later "Rejoining reply…" pill
    // would re-fire a reconnect into a live stream.
    try { el.classList.remove("retryable"); el.onclick = null; } catch (e) {}
  }
}

// Round B: one reconnect path for a dropped stream (status poll failed
// or the SSE read threw). Backs off 1s → 2s → 4s → 8s → 16s, then parks
// on a tappable "Connection lost — tap here to retry" pill instead of
// silently killing the turn. The tap guard covers a finished stream:
// with no activeStreamId there is nothing to reconnect to.
function scheduleStreamReconnect() {
  if (reconnectAttempts < 5) {
    setStatus("Connection dropped — reconnecting…");
    const delay = 1000 * Math.pow(2, reconnectAttempts);
    reconnectAttempts++;
    setTimeout(function () { consumeStream(); }, delay);
  } else {
    setStatus("Connection lost — tap here to retry");
    const el = $("stream-status");
    if (el) {
      try { el.classList.add("retryable"); } catch (e) {}
      el.onclick = function () {
        if (!activeStreamId) { setStatus(null); return; }
        reconnectAttempts = 0;
        setStatus("Reconnecting…");
        consumeStream();
      };
    }
  }
}

function showError(title, text) {
  const es = $("error-screen");
  if (es) es.hidden = false;
  const et = $("error-title");
  if (et) et.textContent = title;
  const ex = $("error-text");
  if (ex) ex.textContent = text;
  ["view-threads", "view-chat", "view-approvals", "view-secure", "composer", "media-panel"].forEach(function (id) {
    const el = $(id);
    if (el) el.hidden = true;
  });
  const toast = $("toast");
  if (toast) toast.hidden = true;
}

// --- Round A: day separators ------------------------------------------
// iMessage-style date pills ("Today", "Yesterday", "Monday, Nov 30").
// Pure label function, exported for unit tests.
function dateSeparatorLabel(ts, nowMs) {
  let d;
  try {
    d = /^\d+$/.test(String(ts)) ? new Date(Number(ts)) : new Date(ts);
  } catch (e) {
    return "";
  }
  if (!d || isNaN(d.getTime())) return "";
  const now = nowMs != null ? new Date(nowMs) : new Date();
  function dayStart(x) {
    const y = new Date(x);
    y.setHours(0, 0, 0, 0);
    return y.getTime();
  }
  const diff = Math.round((dayStart(now) - dayStart(d)) / 86400000);
  if (diff === 0) return "Today";
  if (diff === 1) return "Yesterday";
  try {
    return d.toLocaleDateString([], { weekday: "long", month: "short", day: "numeric" });
  } catch (e) {
    return d.toDateString();
  }
}

// Idempotent: removes every existing .date-sep, then inserts one before
// the first dated bubble of each day. Returns the net scrollHeight
// change so the prepend path in loadChat can hold the viewport steady.
// Bubbles without a timestamp (live turns, optimistic sends) stay in
// the current day group — they are never given a wrong date.
function renderDateSeparators() {
  const container = $("messages");
  if (!container) return 0;
  let before = 0;
  try { before = container.scrollHeight; } catch (e) {}
  const existing = container.querySelectorAll(".date-sep");
  for (let i = 0; i < existing.length; i++) {
    try { existing[i].remove(); } catch (e) {}
  }
  let lastLabel = null;
  const children = [];
  for (let i = 0; i < container.children.length; i++) children.push(container.children[i]);
  for (let i = 0; i < children.length; i++) {
    const child = children[i];
    if (!child || !child.classList || !child.classList.contains("msg")) continue;
    if (child.classList.contains("msg-skeleton")) continue;
    const ts = child.dataset ? child.dataset.msgTs : "";
    const label = ts ? dateSeparatorLabel(ts) : "";
    if (!label) continue;
    if (label === lastLabel) continue;
    lastLabel = label;
    const sep = document.createElement("div");
    sep.className = "date-sep";
    sep.textContent = label;
    try { container.insertBefore(sep, child); } catch (e) {}
  }
  let after = before;
  try { after = container.scrollHeight; } catch (e) {}
  return after - before;
}

// --- Round A: designed chat states -------------------------------------
// The chat view used to be blank while the first page fetched, blank
// when a thread had no messages, and blank-but-for-a-toast when a fetch
// failed. All three now render in place: skeleton bubbles, an empty
// state, and a retryable inline error. clearChatOverlays removes all
// three (a fresh load, a send, or a retry all clear them first).
function clearChatOverlays() {
  const container = $("messages");
  if (!container) return;
  const els = container.querySelectorAll(".msg-skeleton, .chat-error, .empty");
  for (let i = 0; i < els.length; i++) {
    try { els[i].remove(); } catch (e) {}
  }
}

function showChatLoading() {
  const container = $("messages");
  if (!container) return;
  clearChatOverlays();
  const frag = document.createDocumentFragment();
  for (let i = 0; i < 3; i++) {
    const sk = document.createElement("div");
    sk.className = "msg assistant msg-skeleton";
    try { sk.setAttribute("aria-hidden", "true"); } catch (e) {}
    const line = document.createElement("div");
    line.className = "msg-skeleton-line";
    sk.append(line);
    frag.append(sk);
  }
  container.append(frag);
}

function showChatInlineError(message) {
  const container = $("messages");
  if (!container) return;
  clearChatOverlays();
  const div = document.createElement("div");
  div.className = "chat-error";
  try { div.setAttribute("role", "alert"); } catch (e) {}
  const text = document.createElement("div");
  text.className = "chat-error-text";
  text.textContent = message || "Couldn't load messages.";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "ghost";
  btn.textContent = "Retry";
  btn.addEventListener("click", function () {
    haptic("impact", "light");
    openThread(currentChat, currentThreadTitle).catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
  });
  div.append(text, btn);
  container.append(div);
}

function maybeShowChatEmpty() {
  const container = $("messages");
  if (!container) return;
  if (container.querySelector(".msg")) return;
  if (container.querySelector(".empty, .chat-error, .msg-skeleton")) return;
  const empty = document.createElement("div");
  empty.className = "empty";
  try { empty.setAttribute("role", "status"); } catch (e) {}
  empty.textContent = "No messages yet — send the first one.";
  container.append(empty);
}

// --- Round A: search inside the open chat ------------------------------
// Client-side over the messages currently loaded (the same newest-page
// window loadChat holds). Pure matcher, exported for unit tests.
function chatMessageMatches(text, query) {
  const q = String(query == null ? "" : query).trim().toLowerCase();
  if (q === "") return true;
  return String(text == null ? "" : text).toLowerCase().indexOf(q) !== -1;
}

function filterChatMessages(query) {
  const container = $("messages");
  const countEl = $("chat-search-count");
  const q = String(query == null ? "" : query).trim();
  let total = 0;
  let shown = 0;
  if (container) {
    const nodes = container.querySelectorAll(".msg");
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      // Round B: the typing bubble is not a message — it has no text to
      // match and must not count in "N matches of M".
      if (el.classList && (el.classList.contains("msg-skeleton") || el.classList.contains("typing"))) continue;
      total++;
      const text = el.dataset && typeof el.dataset.msgText === "string" ? el.dataset.msgText : (el.textContent || "");
      const match = chatMessageMatches(text, q);
      el.hidden = !match;
      if (match) shown++;
    }
    const seps = container.querySelectorAll(".date-sep");
    for (let i = 0; i < seps.length; i++) seps[i].hidden = q !== "";
  }
  if (countEl) {
    if (q === "") countEl.textContent = "";
    else if (shown === 0) countEl.textContent = "No matches";
    else countEl.textContent = shown + (shown === 1 ? " match" : " matches") + " of " + total;
  }
  if (q === "") {
    try { renderDateSeparators(); } catch (e) {}
  }
  return shown;
}

function showView(name) {
  // Round B: the long-press menu is anchored to a bubble in the chat —
  // switching views must take it down, or it floats over Approvals /
  // Secure / Threads with no bubble under it. (goBack already closes
  // it first; header buttons did not.)
  try { closeContextMenu(); } catch (e) {}
  ["view-threads", "view-chat", "view-approvals", "view-secure"].forEach(function (id) {
    const el = $(id);
    if (el) el.hidden = id !== ("view-" + name);
  });
  const composer = $("composer");
  if (composer) composer.hidden = name !== "chat";
  if (name !== "chat") {
    const panel = $("media-panel");
    if (panel) panel.hidden = true;
    mediaPanelOpen = false;
    // Round B: a chat search belongs to the chat view. Leaving with a
    // query typed left the box saying "hello" and the count saying "2
    // matches of 3" over a freshly painted, unfiltered thread on return.
    const search = $("chat-search");
    if (search) search.value = "";
    const countEl = $("chat-search-count");
    if (countEl) countEl.textContent = "";
  }
  // Round A: views fade+rise in instead of blinking on (see .view-enter
  // in app.css); the Telegram BackButton / MainButton follow the view.
  try {
    const active = $("view-" + name);
    if (active) {
      active.classList.remove("view-enter");
      void active.offsetWidth;
      active.classList.add("view-enter");
    }
  } catch (e) {}
  try { updateTelegramBackButton(); } catch (e) {}
  try { updateTelegramMainButton(); } catch (e) {}
  try { updateNewChatButton(); } catch (e) {}
}

function setSendEnabled(enabled) {
  const btn = $("btn-send");
  if (btn) btn.disabled = !enabled;
}

function shortFilename(url) {
  try {
    const u = new URL(url, (typeof location !== "undefined" && location.href) ? location.href : "http://localhost/");
    const name = decodeURIComponent((u.pathname.split("/").pop() || ""));
    return name || "media";
  } catch (e) {
    const parts = String(url).split("/");
    const last = parts[parts.length - 1] || "";
    try {
      return decodeURIComponent(last) || "media";
    } catch (e2) {
      return last || "media";
    }
  }
}

function voiceRecordingSupported() {
  try {
    return typeof navigator !== "undefined" && !!navigator.mediaDevices &&
      typeof navigator.mediaDevices.getUserMedia === "function" &&
      typeof window !== "undefined" && typeof window.MediaRecorder === "function";
  } catch (e) {
    return false;
  }
}

function pickVoiceMimeType() {
  if (!voiceRecordingSupported()) return "";
  try {
    const mimes = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus", "audio/ogg", ""];
    for (let i = 0; i < mimes.length; i++) {
      const mime = mimes[i];
      if (mime === "" || (window.MediaRecorder.isTypeSupported && window.MediaRecorder.isTypeSupported(mime))) {
        return mime;
      }
    }
    return "";
  } catch (e) {
    return "";
  }
}

function updateVoiceButton() {
  const btn = $("btn-voice");
  if (!btn) return;
  if (!voiceRecordingSupported()) {
    btn.disabled = true;
    btn.title = "Voice recording isn't available in this Telegram WebView";
    btn.classList.add("unavailable");
    btn.classList.remove("recording");
    return;
  }
  btn.disabled = false;
  if (voiceRecording) {
    btn.classList.add("recording");
  } else {
    btn.classList.remove("recording");
  }
  btn.title = "Record a voice note";
}

async function startVoiceRecording() {
  if (!voiceRecordingSupported()) {
    showToast("Voice recording isn't available in this Telegram WebView — send a voice note in the DM instead.");
    return;
  }
  if (voiceRecording || streaming) return;
  let stream = null;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    showToast("Couldn't start recording — check microphone permission, or send a voice note in the DM instead.");
    voiceRecording = false;
    updateVoiceButton();
    return;
  }
  voiceStream = stream;
  voiceChunks = [];
  const mimeType = pickVoiceMimeType();
  let recorder = null;
  try {
    const options = mimeType ? { mimeType: mimeType } : undefined;
    recorder = new MediaRecorder(stream, options);
  } catch (e) {
    try {
      stream.getTracks().forEach(function (t) {
        if (t && typeof t.stop === "function") t.stop();
      });
    } catch (e2) {}
    voiceStream = null;
    showToast("Couldn't start recording — check microphone permission, or send a voice note in the DM instead.");
    voiceRecording = false;
    updateVoiceButton();
    return;
  }
  mediaRecorder = recorder;
  recorder.ondataavailable = function (e) {
    if (e && e.data && e.data.size > 0) voiceChunks.push(e.data);
  };
  recorder.onstop = function () {
    const type = recorder.mimeType || mimeType || "audio/webm";
    const blob = new Blob(voiceChunks, { type: type });
    finishVoiceRecording(blob).catch(function () {});
  };
  const status = $("voice-status");
  if (status) status.hidden = false;
  voiceSeconds = 0;
  const textEl = $("voice-status-text");
  if (textEl) textEl.textContent = "Recording… 0s";
  if (voiceTimer) clearInterval(voiceTimer);
  voiceTimer = setInterval(function () {
    voiceSeconds += 1;
    const el = $("voice-status-text");
    if (el) el.textContent = "Recording… " + voiceSeconds + "s";
  }, 1000);
  voiceRecording = true;
  updateVoiceButton();
  try {
    recorder.start();
  } catch (e) {
    if (voiceTimer) {
      clearInterval(voiceTimer);
      voiceTimer = null;
    }
    const st = $("voice-status");
    if (st) st.hidden = true;
    try {
      stream.getTracks().forEach(function (t) {
        if (t && typeof t.stop === "function") t.stop();
      });
    } catch (e2) {}
    mediaRecorder = null;
    voiceStream = null;
    voiceRecording = false;
    updateVoiceButton();
    showToast("Couldn't start recording — check microphone permission, or send a voice note in the DM instead.");
  }
}

function stopVoiceRecording() {
  if (mediaRecorder && voiceRecording) {
    try {
      mediaRecorder.stop();
    } catch (e) {}
  }
  if (voiceTimer) {
    clearInterval(voiceTimer);
    voiceTimer = null;
  }
  const status = $("voice-status");
  if (status) status.hidden = true;
  if (voiceStream) {
    try {
      voiceStream.getTracks().forEach(function (t) {
        if (t && typeof t.stop === "function") t.stop();
      });
    } catch (e) {}
  }
  mediaRecorder = null;
  voiceStream = null;
  voiceRecording = false;
  updateVoiceButton();
}

async function finishVoiceRecording(blob) {
  if (!blob || blob.size === 0) {
    showToast("Couldn't hear anything in that voice note.");
    return;
  }
  const fd = new FormData();
  fd.append("audio", blob, "voice.webm");
  fd.append("token", sessionToken);
  try {
    const res = await fetch("/tg-voice-transcribe", {
      method: "POST",
      body: fd,
      cache: "no-store"
    });
    let data = {};
    try {
      data = await res.json();
    } catch (e) {
      data = {};
    }
    if (!res.ok) {
      showToast((data && (data.message || data.error)) || "Voice transcription failed");
      return;
    }
    const transcript = (data.transcript || "").trim();
    if (!transcript) {
      showToast("Couldn't hear anything in that voice note.");
      return;
    }
    sendVoicePrompt(transcript);
  } catch (e) {
    showToast("Voice transcription failed");
  }
}

function sendVoicePrompt(transcript) {
  handleSend(voiceNotePrompt(transcript));
}

async function listenToMessage(text, anchorEl, buttonEl) {
  const spoken = truncateForSpeech(text);
  if (!spoken) return;
  if (buttonEl) {
    buttonEl.disabled = true;
    buttonEl.textContent = "Loading voice…";
  }
  try {
    const res = await fetch("/tg-speak", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: sessionToken, text: spoken }),
      cache: "no-store"
    });
    if (!res.ok) {
      let data = {};
      try {
        data = await res.json();
      } catch (e) {
        data = {};
      }
      showToast((data && (data.message || data.error)) || ("Voice failed (" + res.status + ")"));
      if (buttonEl) {
        buttonEl.disabled = false;
        buttonEl.textContent = "Listen";
      }
      return;
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    if (anchorEl && anchorEl._ttsAudio) {
      const prevAudio = anchorEl._ttsAudio;
      try {
        if (prevAudio && prevAudio.parentNode) prevAudio.parentNode.removeChild(prevAudio);
      } catch (e) {}
      anchorEl._ttsAudio = null;
    }
    if (anchorEl && anchorEl._ttsUrl) {
      try {
        URL.revokeObjectURL(anchorEl._ttsUrl);
      } catch (e) {}
      anchorEl._ttsUrl = null;
    }
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.autoplay = true;
    audio.preload = "auto";
    audio.className = "audio-player";
    audio.src = url;
    if (anchorEl) anchorEl.append(audio);
    if (anchorEl) {
      anchorEl._ttsAudio = audio;
      anchorEl._ttsUrl = url;
    }
    if (buttonEl) {
      buttonEl.disabled = false;
      buttonEl.textContent = "Listen";
    }
  } catch (e) {
    showToast("Voice playback failed");
    if (buttonEl) {
      buttonEl.disabled = false;
      buttonEl.textContent = "Listen";
    }
  }
}

function renderMessage(msg) {
  const div = document.createElement("div");
  const role = msg && msg.role === "user" ? "user" : "assistant";
  div.className = "msg " + role;
  div.dataset.msgRole = role;
  if (msg && typeof msg.key === "string" && msg.key !== "") div.dataset.msgKey = msg.key;
  if (msg && typeof msg.text === "string") div.dataset.msgText = msg.text;
  // Round A: keep the raw timestamp on the node so date separators can
  // group by day without re-parsing the rendered "2:41 PM" label.
  if (msg && typeof msg.ts === "string" && msg.ts !== "") div.dataset.msgTs = msg.ts;
  // Round A: bubbles are focusable + labelled (keyboard users can Tab to
  // a bubble and press Enter for the long-press menu — see
  // attachMessageGestures).
  try {
    div.tabIndex = 0;
    div.setAttribute("role", "article");
    div.setAttribute("aria-label", role === "user" ? "Your message" : ((BOT_NAMES[bot] || bot || "Assistant") + " message"));
  } catch (e) {}
  const label = document.createElement("div");
  label.className = "role";
  label.textContent = role === "user" ? "You" : (BOT_NAMES[bot] || bot || "Assistant");
  const text = document.createElement("div");
  text.className = "msg-text";
  text.style.whiteSpace = "pre-wrap";
  text.textContent = msg && msg.text != null ? String(msg.text) : "";
  div.append(label, text);
  // Bug 3 fix round: the per-message "Copy" button is gone — Copy now
  // lives in the long-press context menu (openMessageMenu). The Listen
  // button below is untouched.
  if (msg && typeof msg.status === "string" && msg.status !== "") {
    const status = document.createElement("div");
    status.className = "msg-status";
    status.textContent = msg.status;
    div.append(status);
  }
  if (msg && typeof msg.ts === "string" && msg.ts !== "") {
    const ts = document.createElement("div");
    ts.className = "msg-ts";
    try {
      // A numeric-epoch timestamp ("1712345678900") is not parseable by
      // new Date(string) — construct from the number instead.
      // iMessage-style: compact time only ("2:41 PM"); the full date is
      // kept on the title attribute.
      const d = /^\d+$/.test(msg.ts) ? new Date(Number(msg.ts)) : new Date(msg.ts);
      if (isNaN(d.getTime())) {
        ts.textContent = msg.ts;
      } else {
        try {
          ts.textContent = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
        } catch (e) {
          ts.textContent = d.toLocaleString();
        }
        try { ts.title = d.toLocaleString(); } catch (e) {}
      }
    } catch (e) {
      ts.textContent = msg.ts;
    }
    div.append(ts);
  }
  if (role !== "user" && msg && msg.text != null && String(msg.text).trim() !== "") {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "listen-btn";
    btn.textContent = "Listen";
    btn.addEventListener("click", function () {
      listenToMessage(msg.text, div, btn).catch(function (e) {
        showToast((e && e.message) ? e.message : "Voice playback failed");
      });
    });
    div.append(btn);
  }
  if (Array.isArray(msg && msg.media)) {
    msg.media.forEach(function (url) {
      if (isAudioUrl(url)) {
        const audio = document.createElement("audio");
        audio.controls = true;
        audio.preload = "none";
        audio.className = "audio-player";
        audio.src = url;
        div.append(audio);
      }
      if (isImageUrl(url)) {
        // Inline image via authenticated backend proxy (session cookies
        // stay in browser; raw muse.ai/blob URLs are dead outside it).
        const img = document.createElement("img");
        img.className = "msg-image";
        img.loading = "lazy";
        img.alt = "Image";
        img.src = attachmentProxyUrl(url);
        img.addEventListener("click", function () { openExternalLink(new URL(img.src, location.href).href); });
        img.addEventListener("error", function () {
          const ph = document.createElement("div");
          ph.className = "msg-image-unavailable";
          ph.textContent = "Image unavailable";
          img.replaceWith(ph);
        });
        div.append(img);
      } else if (!isAudioUrl(url)) {
        const mediaBtn = document.createElement("button");
        mediaBtn.type = "button";
        mediaBtn.className = "media-link link-btn";
        mediaBtn.textContent = friendlyMediaLabel(url);
        mediaBtn.addEventListener("click", function () {
          openExternalLink(attachmentProxyUrl(url).startsWith("/") ? new URL(attachmentProxyUrl(url), location.href).href : url);
        });
        div.append(mediaBtn);
      }
    });
  }
  attachMessageGestures(div);
  renderReactionChip(div);
  return div;
}

function copyMessageText(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => legacyCopy(text));
  }
  return legacyCopy(text);
}

function legacyCopy(text) {
  const textarea = document.createElement("textarea");
  try {
    textarea.value = text;
    document.body.appendChild(textarea);
    textarea.select();
    const copied = document.execCommand("copy");
    if (!copied) {
      throw new Error("Copy failed");
    }
    return Promise.resolve();
  } catch (error) {
    return Promise.reject(error);
  } finally {
    document.body.removeChild(textarea);
  }
}

// --- Bug 2/3 fix round: typing indicator, long-press menu, reactions ---
// No backend reaction endpoint exists (tg_miniapp.py / tg_stream.py expose
// only /tg-chats, /tg-chat, /tg-media*, /tg-stream*, /tg-approvals* and
// /tg-secure-* — no /tg-react), so reactions are LOCAL-ONLY, stored in
// localStorage per thread+message. Nothing here pretends the server got
// them: the toast says "saved on this device".

function botDisplayName() {
  return BOT_NAMES[bot] || bot || "Assistant";
}

function setTypingPhase(phase) {
  // Honest phases only, from real server state. No phase = no claim.
  const labels = { queued: " is queued", thinking: " is thinking",
    tool: " is using tools", writing: " is writing",
    approval: " needs approval" };
  if (!typingBubbleEl || !labels[phase]) return;
  const label = typingBubbleEl.querySelector(".role");
  if (label) label.textContent = botDisplayName() + labels[phase];
}

function showTypingBubble() {
  // A thread switch / full reload replaces #messages, orphaning a bubble
  // this variable still points at. An orphan must not block a fresh one.
  // MERGE NOTE: strict `=== false` (was `!isConnected` in the typing
  // worker's file). In a real DOM isConnected is always a boolean, so
  // behaviour there is identical: attached -> true (keep), detached
  // orphan -> false (reset). The loose form also fired when isConnected
  // is undefined (e.g. the scroll suite's FakeEl, which never defines
  // it), wrongly discarding a live bubble and breaking the singleton.
  try { if (typingBubbleEl && typingBubbleEl.isConnected === false) typingBubbleEl = null; } catch (e) {}
  if (typingBubbleEl) return typingBubbleEl;
  const msgs = $("messages");
  if (!msgs) return null;
  const stick = shouldStickToBottom();
  const div = document.createElement("div");
  div.className = "msg assistant typing";
  div.dataset.msgRole = "assistant";
  const label = document.createElement("div");
  label.className = "role";
  label.textContent = botDisplayName() + " is thinking";
  const dots = document.createElement("div");
  dots.className = "typing-dots";
  try { dots.setAttribute("aria-label", botDisplayName() + " is typing"); } catch (e) {}
  for (let i = 0; i < 3; i++) dots.append(document.createElement("span"));
  div.append(label, dots);
  msgs.append(div);
  typingBubbleEl = div;
  if (stick) scrollToBottom();
  return div;
}

function hideTypingBubble() {
  if (!typingBubbleEl) return;
  try {
    if (typingBubbleEl.parentNode) typingBubbleEl.parentNode.removeChild(typingBubbleEl);
    else typingBubbleEl.remove();
  } catch (e) {}
  typingBubbleEl = null;
}

function isTypingBubbleVisible() {
  return !!typingBubbleEl;
}

// Stable identity for a bubble: the backend msg.key when present, else a
// hash of thread + role + text. Reactions are keyed per thread so the same
// text in two chats does not share a reaction.
function reactionKeyFor(el) {
  const thread = currentChat != null ? String(currentChat) : "";
  if (el && el.dataset && typeof el.dataset.msgKey === "string" && el.dataset.msgKey !== "") {
    return "thread:" + thread + "|key:" + el.dataset.msgKey;
  }
  const text = (el && el.dataset && typeof el.dataset.msgText === "string") ? el.dataset.msgText : "";
  const role = (el && el.dataset && typeof el.dataset.msgRole === "string") ? el.dataset.msgRole : "";
  const s = role + "\n" + text;
  let h = 0;
  for (let i = 0; i < s.length; i++) h = ((h << 5) - h + s.charCodeAt(i)) | 0;
  return "thread:" + thread + "|hash:" + role + ":" + h;
}

function loadReactions() {
  try {
    if (typeof localStorage === "undefined") return {};
    const raw = localStorage.getItem(REACTIONS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch (e) {
    return {};
  }
}

function saveReactions(map) {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(REACTIONS_STORAGE_KEY, JSON.stringify(map));
  } catch (e) {}
}

function getReaction(el) {
  try {
    return loadReactions()[reactionKeyFor(el)] || null;
  } catch (e) {
    return null;
  }
}

function setReaction(el, emoji) {
  const map = loadReactions();
  const key = reactionKeyFor(el);
  if (emoji) map[key] = emoji;
  else delete map[key];
  saveReactions(map);
  renderReactionChip(el);
}

// Re-renders the small emoji chip under a bubble (or removes it when the
// reaction was cleared). Called from renderMessage so a stored reaction
// survives thread switches and history reloads.
function renderReactionChip(el) {
  if (!el || !el.children) return;
  for (let i = el.children.length - 1; i >= 0; i--) {
    if (el.children[i] && el.children[i].className === "msg-reaction") {
      try {
        if (el.children[i].parentNode) el.children[i].parentNode.removeChild(el.children[i]);
        else el.children[i].remove();
      } catch (e) {}
    }
  }
  const reaction = getReaction(el);
  if (!reaction) return;
  const chip = document.createElement("div");
  chip.className = "msg-reaction";
  chip.textContent = reaction;
  el.append(chip);
}

function messageTextOf(el) {
  if (el && el.dataset && typeof el.dataset.msgText === "string" && el.dataset.msgText !== "") {
    return el.dataset.msgText;
  }
  // Streaming bubble: the text lives in the .msg-text child and grows as
  // chunks arrive; dataset.msgText is not set for it.
  if (el && el.children) {
    for (let i = 0; i < el.children.length; i++) {
      if (el.children[i] && el.children[i].className === "msg-text") {
        return el.children[i].textContent || "";
      }
    }
  }
  return "";
}

function isContextMenuOpen() {
  return !!ctxMenuEl;
}

function closeContextMenu() {
  if (!ctxMenuEl) return;
  const menu = ctxMenuEl;
  ctxMenuEl = null;
  ctxMenuTarget = null;
  try {
    if (menu.parentNode) menu.parentNode.removeChild(menu);
    else menu.remove();
  } catch (e) {}
  if (ctxMenuOutsideHandler && typeof document !== "undefined" &&
      typeof document.removeEventListener === "function") {
    try {
      document.removeEventListener("pointerdown", ctxMenuOutsideHandler, true);
      document.removeEventListener("keydown", ctxMenuOutsideHandler, true);
    } catch (e) {}
  }
  ctxMenuOutsideHandler = null;
}

// Quote-prefill reply: there is no threaded-reply backend, so Reply puts a
// "> quoted first line" at the top of the composer and focuses it — the
// user types after it and the quote goes out as part of the message.
function startReply(msgEl) {
  const text = messageTextOf(msgEl);
  if (!text) {
    showToast("Nothing to reply to");
    return;
  }
  const input = $("prompt-input");
  if (!input) {
    showToast("Couldn't open the composer");
    return;
  }
  const firstLine = String(text).split("\n")[0].slice(0, 120);
  const quote = "> " + firstLine + "\n";
  try {
    input.value = quote + (input.value ? input.value : "");
  } catch (e) {
    try { input.value = quote; } catch (e2) {}
  }
  try { autoGrow(input); } catch (e) {}
  try { if (input.focus) input.focus(); } catch (e) {}
  try {
    if (input.setSelectionRange) input.setSelectionRange(input.value.length, input.value.length);
  } catch (e) {}
}

function openMessageMenu(msgEl, x, y) {
  closeContextMenu();
  const text = messageTextOf(msgEl);
  const menu = document.createElement("div");
  menu.className = "msg-menu";
  try { menu.setAttribute("role", "menu"); } catch (e) {}
  const current = getReaction(msgEl);
  const row = document.createElement("div");
  row.className = "msg-menu-reactions";
  REACTION_EMOJIS.forEach(function (emoji) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "msg-menu-reaction" + (current === emoji ? " active" : "");
    try { b.setAttribute("role", "menuitem"); } catch (e) {}
    b.textContent = emoji;
    b.addEventListener("click", function () {
      const removing = current === emoji;
      setReaction(msgEl, removing ? null : emoji);
      haptic("selection");
      showToast(removing ? "Reaction removed" : "Reaction saved on this device");
      closeContextMenu();
    });
    row.append(b);
  });
  menu.append(row);
  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "msg-menu-copy";
  try { copyBtn.setAttribute("role", "menuitem"); } catch (e) {}
  copyBtn.textContent = "Copy";
  if (!text) copyBtn.disabled = true;
  copyBtn.addEventListener("click", function () {
    copyMessageText(text)
      .then(function () { haptic("selection"); showToast("Copied"); })
      .catch(function () { haptic("notification", "error"); showToast("Copy failed"); });
    closeContextMenu();
  });
  const replyBtn = document.createElement("button");
  replyBtn.type = "button";
  replyBtn.className = "msg-menu-reply";
  try { replyBtn.setAttribute("role", "menuitem"); } catch (e) {}
  replyBtn.textContent = "Reply";
  if (!text) replyBtn.disabled = true;
  replyBtn.addEventListener("click", function () {
    haptic("selection");
    closeContextMenu();
    startReply(msgEl);
  });
  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className = "msg-menu-close";
  try { closeBtn.setAttribute("role", "menuitem"); } catch (e) {}
  closeBtn.textContent = "Close";
  closeBtn.addEventListener("click", function () { closeContextMenu(); });
  menu.append(copyBtn, replyBtn, closeBtn);
  if (document.body) document.body.appendChild(menu);
  // Clamp inside the viewport so a long-press near an edge never pushes
  // the menu off-screen. Round B: clamp against the VISUAL viewport
  // (height + offsetTop) when it exists — with the keyboard open the
  // layout viewport is taller than what the user can see, and the old
  // clamp happily parked the menu underneath the keyboard.
  const vw = (typeof window !== "undefined" && window.innerWidth) || 360;
  let vh = (typeof window !== "undefined" && window.innerHeight) || 640;
  let vo = 0;
  try {
    if (typeof window !== "undefined" && window.visualViewport) {
      if (window.visualViewport.height) vh = window.visualViewport.height;
      if (window.visualViewport.offsetTop) vo = window.visualViewport.offsetTop;
    }
  } catch (e) {}
  let w = 220;
  let h = 220;
  try {
    if (menu.getBoundingClientRect) {
      const r = menu.getBoundingClientRect();
      if (r && r.width) w = r.width;
      if (r && r.height) h = r.height;
    }
  } catch (e) {}
  const left = Math.max(8, Math.min(typeof x === "number" ? x : 8, vw - w - 8));
  const top = Math.max(8, Math.min(typeof y === "number" ? y : 8, vo + vh - h - 8));
  try {
    menu.style.left = left + "px";
    menu.style.top = top + "px";
  } catch (e) {}
  ctxMenuEl = menu;
  ctxMenuTarget = msgEl;
  if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
    ctxMenuOutsideHandler = function (ev) {
      if (!ctxMenuEl) return;
      if (ev && ev.type === "keydown" && ev.key === "Escape") {
        closeContextMenu();
        return;
      }
      if (ev && ev.type === "pointerdown") {
        const t = ev.target;
        if (t === ctxMenuEl) return;
        try {
          if (ctxMenuEl.contains && ctxMenuEl.contains(t)) return;
        } catch (e) {}
        closeContextMenu();
      }
    };
    try {
      document.addEventListener("pointerdown", ctxMenuOutsideHandler, true);
      document.addEventListener("keydown", ctxMenuOutsideHandler, true);
    } catch (e) {}
  }
}

function eventXY(e) {
  if (!e) return { x: 0, y: 0 };
  if (typeof e.clientX === "number") return { x: e.clientX, y: typeof e.clientY === "number" ? e.clientY : 0 };
  const t = (e.touches && e.touches[0]) || (e.changedTouches && e.changedTouches[0]);
  if (t && typeof t.clientX === "number") return { x: t.clientX, y: typeof t.clientY === "number" ? t.clientY : 0 };
  return { x: 0, y: 0 };
}

function isInteractiveTarget(t) {
  if (!t || typeof t.closest !== "function") return false;
  try {
    return !!t.closest("button, a, audio, input, textarea, select");
  } catch (e) {
    return false;
  }
}

// Long-press (~500ms, touch or mouse) + right-click on any bubble opens the
// context menu. A press that moves >10px is a scroll, not a long-press.
// The click right after a long-press is swallowed so the bubble does not
// also act on the tap that opened the menu.
function attachMessageGestures(el) {
  if (!el || typeof el.addEventListener !== "function") return;
  if (el._msgGesturesAttached) return;
  el._msgGesturesAttached = true;
  let timer = null;
  let startX = 0;
  let startY = 0;
  let startT = 0;
  function clearTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }
  function fire(x, y) {
    longPressFired = true;
    setTimeout(function () { longPressFired = false; }, 700);
    haptic("impact", "medium");
    openMessageMenu(el, x, y);
  }
  function onDown(e) {
    if (e && typeof e.button === "number" && e.button !== 0) return;
    if (isInteractiveTarget(e && e.target)) return;
    const p = eventXY(e);
    startX = p.x;
    startY = p.y;
    startT = Date.now();
    clearTimer();
    timer = setTimeout(function () { timer = null; fire(p.x, p.y); }, LONG_PRESS_MS);
  }
  function onMove(e) {
    if (!timer) return;
    const p = eventXY(e);
    if (Math.abs(p.x - startX) > 10 || Math.abs(p.y - startY) > 10) clearTimer();
  }
  function onCancel() {
    // A cancelled gesture (browser took over for a scroll, finger left
    // the bubble) only ever cancels the long-press timer — it must never
    // decide a swipe. The swipe decision lives in onUp alone.
    clearTimer();
  }
  function onUp(e) {
    // Round B: swipe right on a bubble to reply (Telegram / iMessage
    // gesture) — a fast, mostly-horizontal touch flick. The swipe is
    // decided from the gesture's own dx/dy/dt, NOT from whether the
    // long-press timer is still alive. Round A gated on the timer, but
    // a real finger fires pointermove past 10px on the way to a swipe,
    // onMove clears the timer, and pointerup then saw wasTiming=false —
    // swipe-to-reply never fired on a real phone (only in synthetic
    // tests that dispatch down/up with no move in between). Vertical
    // moves are scrolling, slow drags are long-presses; both are
    // excluded by the distance / time / direction gates, and mouse
    // input never swipes. longPressFired still vetoes the swipe, so a
    // long-press-then-drag can never also reply.
    clearTimer();
    if (longPressFired) return;
    if (!e) return;
    const isTouch = (e.pointerType === "touch") ||
      (e.type && e.type.indexOf("touch") === 0);
    if (!isTouch) return;
    const p = eventXY(e);
    const dx = p.x - startX;
    const dy = p.y - startY;
    const dt = Date.now() - startT;
    if (dt <= 600 && dx > 60 && Math.abs(dy) < 40) {
      haptic("impact", "light");
      startReply(el);
    }
  }
  el.addEventListener("contextmenu", function (e) {
    if (isInteractiveTarget(e && e.target)) return;
    try { if (e) e.preventDefault(); } catch (err) {}
    const p = eventXY(e);
    haptic("impact", "medium");
    openMessageMenu(el, p.x, p.y);
  });
  // Round A: keyboard users get the same menu — Enter / Space on a
  // focused bubble opens it centred on the bubble.
  el.addEventListener("keydown", function (e) {
    if (!e || (e.key !== "Enter" && e.key !== " ")) return;
    if (isInteractiveTarget(e.target) && e.target !== el) return;
    try { e.preventDefault(); } catch (err) {}
    let x = 8;
    let y = 8;
    try {
      const r = el.getBoundingClientRect();
      if (r) { x = r.left + r.width / 2; y = r.top + r.height / 2; }
    } catch (err) {}
    haptic("impact", "medium");
    openMessageMenu(el, x, y);
  });
  const hasPointer = typeof window !== "undefined" && typeof window.PointerEvent !== "undefined";
  if (hasPointer) {
    el.addEventListener("pointerdown", onDown);
    el.addEventListener("pointermove", onMove);
    el.addEventListener("pointerup", onUp);
    el.addEventListener("pointercancel", onCancel);
    el.addEventListener("pointerleave", onCancel);
  } else {
    el.addEventListener("touchstart", onDown);
    el.addEventListener("touchmove", onMove);
    el.addEventListener("touchend", onUp);
    el.addEventListener("touchcancel", onCancel);
    el.addEventListener("mousedown", onDown);
    el.addEventListener("mousemove", onMove);
    el.addEventListener("mouseup", onUp);
    el.addEventListener("mouseleave", onCancel);
  }
  el.addEventListener("click", function (e) {
    if (longPressFired) {
      try { if (e) e.preventDefault(); } catch (err) {}
      try { if (e) e.stopPropagation(); } catch (err) {}
      longPressFired = false;
    }
  }, true);
}

// The shim returns errors as { error: { message, type, ... } } — error is an
// OBJECT, not a string. Coerce to a readable string so no error screen ever
// shows "[object Object]".
function errMsg(j, fallback) {
  if (typeof j?.message === 'string' && j.message !== '') return j.message;
  if (typeof j?.error?.message === 'string' && j.error.message !== '') return j.error.message;
  if (j?.error && typeof j.error === 'object') return JSON.stringify(j.error);
  return fallback;
}

async function authenticate() {
  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = tg ? tg.initData : "";
  const res = await fetch("/tg-session", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ initData: initData, bot: bot }),
    cache: "no-store"
  });
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try {
      const j = await res.json();
      msg = errMsg(j, msg);
    } catch (e) {}
    throw new Error(msg);
  }
  const data = await res.json();
  sessionToken = data.token;
  // Round B: a successful re-auth clears the once-per-lifetime flag.
  // The old code set reauthAttempted=true on the first 403 and never
  // cleared it (except in handleSend), so a token expiring a second
  // time in the same session was reported as "Session expired" instead
  // of re-authing again.
  reauthAttempted = false;
  return data;
}

// Round B: one shared re-auth-and-retry for GETs whose URL embeds the
// session token (chat history, approvals, secure requests, media,
// stream status). buildUrl is a function so the retry is built AFTER
// authenticate() refreshes sessionToken — retrying the same URL would
// just replay the expired token. Returns the (possibly retried)
// response; throws when re-auth itself fails. Callers keep their own
// !res.ok handling. Only one re-auth per 403: concurrent callers see
// reauthAttempted and take the plain failure path instead of stacking
// re-auths.
function reauthOnce() {
  // Single-flight: every concurrent 403 awaits the same mint.
  if (!reauthPromise) {
    reauthPromise = authenticate().finally(function () { reauthPromise = null; });
  }
  return reauthPromise;
}

async function fetchWithReauth(buildUrl, opts) {
  let res = await fetch(buildUrl(), opts);
  if (res && (res.status === 403 || res.status === 401)) {
    await reauthOnce();
    res = await fetch(buildUrl(), opts);
  }
  return res;
}

// M6: persistent, retryable thread-list error state, built in JS so no
// index.html change is needed. Distinct from #threads-empty ("No chats
// yet" = empty-success): this block only appears when enumeration itself
// failed, and its Retry button re-runs loadThreads.
function showThreadsError(message) {
  const view = $("view-threads");
  if (!view) return;
  let box = $("threads-error");
  if (!box) {
    box = document.createElement("div");
    box.id = "threads-error";
    box.className = "threads-error";
    const text = document.createElement("div");
    text.id = "threads-error-text";
    text.className = "threads-error-text";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.id = "btn-threads-retry";
    retry.className = "ghost wide";
    retry.textContent = "Retry loading chats";
    retry.addEventListener("click", function () {
      loadThreads().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
    });
    box.append(text, retry);
    view.append(box);
  }
  const textEl = $("threads-error-text");
  if (textEl) textEl.textContent = message || "Couldn't load chats.";
  box.hidden = false;
  const empty = $("threads-empty");
  if (empty) empty.hidden = true;
}

function clearThreadsError() {
  const box = $("threads-error");
  if (box) box.hidden = true;
}

// r7: thread-row builder, shared by the fresh list render and the
// cached boot paint so both paint identical rows. Appends rows to
// #thread-list; the caller clears the list first.
function renderThreadRows(chats) {
  const list = $("thread-list");
  (Array.isArray(chats) ? chats : []).forEach(function (chat) {
  // Round 3: Muse-like row — avatar + two lines (title + time /
  // preview). The whole row is the tap target (role=button, keyboard
  // operable); the old separate "Open" button is gone. Live activity
  // is a dot + "Live now" in the preview line; the OPEN state is
  // applied separately by markOpenThread() below.
  const target = threadTargetOf(chat);
  const title = threadTitleOf(chat);
  const row = document.createElement("div");
  row.className = "thread";
  row.dataset.target = target;
  row.setAttribute("role", "button");
  row.setAttribute("tabindex", "0");
  row.setAttribute("aria-label", "Open chat: " + title);
  const open = function () {
    haptic("selection");
    openThread(target, title).catch(function (e) { showToast(e && e.message ? e.message : "Failed to open"); });
  };
  row.addEventListener("click", open);
  row.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); }
  });
  const avatar = document.createElement("span");
  avatar.className = "t-avatar";
  avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = (title.trim().charAt(0) || "\u2022").toUpperCase();
  const body = document.createElement("div");
  body.className = "t-body";
  const top = document.createElement("div");
  top.className = "t-top";
  const titleEl = document.createElement("span");
  titleEl.className = "t-title";
  titleEl.textContent = title;
  top.append(titleEl);
  const pv = threadPreviewOf(chat);
  const timeText = formatThreadTime(pv.ts);
  if (timeText) {
    const timeEl = document.createElement("span");
    timeEl.className = "t-time";
    timeEl.textContent = timeText;
    top.append(timeEl);
  }
  const unread = threadUnreadOf(chat);
  if (unread > 0) {
    row.classList.add("thread-has-unread");
    const badge = document.createElement("span");
    badge.className = "t-unread";
    badge.textContent = unread > 99 ? "99+" : String(unread);
    top.append(badge);
  }
  const openPill = document.createElement("span");
  openPill.className = "t-open-pill";
  openPill.textContent = "Open";
  top.append(openPill);
  body.append(top);
  if (pv.preview || (chat && chat.active === true)) {
    const previewLine = document.createElement("div");
    previewLine.className = "t-preview";
    if (chat && chat.active === true) {
      row.classList.add("thread-live");
      const live = document.createElement("span");
      live.className = "t-live";
      const dot = document.createElement("span");
      dot.className = "t-live-dot";
      live.append(dot, document.createTextNode("Live now"));
      previewLine.append(live);
    }
    if (pv.preview) {
      const prevEl = document.createElement("span");
      prevEl.className = "t-preview-text";
      prevEl.textContent = pv.preview;
      previewLine.append(prevEl);
    }
    body.append(previewLine);
  }
  row.append(avatar, body);
  if (list) list.append(row);
  });
}

async function fetchThreadsPage(offset, append) {
  let res;
  try {
    res = await fetch("/tg-chats?token=" + enc(sessionToken) + "&limit=20&offset=" + offset, { cache: "no-store" });
  } catch (e) {
    // M6: a network failure enumerating threads is an error state, not an
    // empty list — surface the retryable block, then throw for callers.
    showThreadsError("Couldn't reach Muse — check your connection and retry.");
    throw e;
  }
  if (res.status === 403 && !reauthAttempted) {
    // M7: session token expired while idle (1800 s sliding TTL) — re-auth
    // once via /tg-session and retry, instead of failing the list load.
    try {
      reauthAttempted = true;
      await authenticate();
      res = await fetch("/tg-chats?token=" + enc(sessionToken) + "&limit=20&offset=" + offset, { cache: "no-store" });
    } catch (e2) {
      showThreadsError("Session expired — reopen the app from Telegram to sign in again.");
      throw new Error("Session expired");
    }
  }
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try { const j = await res.json(); msg = errMsg(j, msg); } catch (e) {}
    // M6: non-OK enumeration (shim 502/503, driver "sidebar did not
    // render") is a failure, never an empty list.
    showThreadsError("Couldn't load chats: " + msg);
    throw new Error(msg);
  }
  const data = await res.json();
  // M6: a 200 with an empty list is empty-success only when the backend
  // says enumeration ran (tg_miniapp annotates enumeration:"ok"); anything
  // else is treated as a failed enumeration, not "no chats".
  if (!Array.isArray(data.chats)) {
    showThreadsError("Couldn't load chats: unexpected response.");
    throw new Error("unexpected thread list response");
  }
  clearThreadsError();
  const chats = Array.isArray(data.chats) ? data.chats : [];
  if (!append) firstPageChats = chats;
  const list = $("thread-list");
  if (list && !append) list.replaceChildren();
  // r7: persist the first page so the next open paints the list instantly.
  // Merge guard (perf-r7): never persist a server-stale list over the
  // durable cache — the background refresh will persist the fresh one.
  if (!append && offset === 0 && data.stale !== true) { try { persistThreadsList(chats, data.total); } catch (e) {} }
  renderThreadRows(chats);

  // Round 3: the open indicator survives a list refresh — re-mark the
  // row for the thread currently open in the chat view.
  try { markOpenThread(); } catch (e) {}
  threadsOffset = offset + chats.length;
  if (!append && chats.length > 0) {
    firstThreadTitle = threadTitleOf(chats[0]);
    firstThreadTarget = threadTargetOf(chats[0]);
  }
  const more = $("btn-more-threads");
  if (more) more.hidden = !(threadsOffset < (data.total || 0));
  const empty = $("threads-empty");
  if (empty) empty.hidden = (threadsOffset !== 0);
  const s = $("thread-search");
  if (s) filterThreads(s.value);
  return data;
}

let threadSearchWired = false;

async function loadThreads() {
  threadsOffset = 0;
  firstThreadTitle = null;
  firstThreadTarget = null;
  firstPageChats = [];
  const list = $("thread-list");
  // Phone-proof round: never blank a cached list paint while the
  // refresh fetches — stale paint stays, fresh rows replace on land
  // (fetchThreadsPage clears before rendering). Spinner only when
  // there is nothing on screen yet.
  const hasPaint = !!(list && list.children && list.children.length > 0);
  const more = $("btn-more-threads");
  if (more && !hasPaint) more.hidden = true;
  const empty = $("threads-empty");
  if (empty && !hasPaint) empty.hidden = true;
  const loading = $("threads-loading");
  if (loading) loading.hidden = hasPaint;
  if (!threadSearchWired) {
    const search = $("thread-search");
    if (search) {
      search.addEventListener("input", () => filterThreads(search.value));
      threadSearchWired = true;
    }
  }
  try {
    await fetchThreadsPage(0, false);
  } finally {
    if (loading) loading.hidden = true;
  }
}

function filterThreads(query) {
  const q = (query || "").trim().toLowerCase();
  const list = $("thread-list");
  const empty = $("threads-empty");
  let visible = 0;
  if (list) {
    for (const row of list.children) {
      if (!row.classList.contains("thread")) continue;
      const titleEl = row.querySelector(".t-title");
      const prevEl = row.querySelector(".t-preview-text");
      // Round 3: search matches the preview text too, not just the title.
      const hay = ((titleEl ? titleEl.textContent : "") + " " + (prevEl ? prevEl.textContent : "")).toLowerCase();
      const match = q === "" || hay.includes(q);
      row.hidden = !match;
      if (match) visible++;
    }
  }
  if (!empty) return;
  if (q === "") {
    empty.textContent = "No chats yet.";
    empty.hidden = visible !== 0;
    return;
  }
  if (visible === 0) {
    empty.textContent = "No chats match your search.";
    empty.hidden = false;
  } else {
    empty.hidden = true;
  }
}

// Round B: drop incoming history already on screen, by stable key when
// the driver ships one, else by (role, trimmed text). Delta and prepend
// used to dedup differently — delta matched keyless messages by text,
// prepend kept every keyless message — so a Load-older page of keyless
// messages (older driver, or a re-opened thread) painted duplicates.
// One helper, both paths.
function dedupeAgainstDom(container, messages) {
  if (!container || typeof container.querySelectorAll !== "function") return messages;
  try {
    const seenKeys = {};
    const seenSigs = {};
    const keyed = container.querySelectorAll("[data-msg-key]");
    for (let i = 0; i < keyed.length; i++) {
      const k = keyed[i] && keyed[i].dataset ? keyed[i].dataset.msgKey : null;
      if (k) seenKeys[k] = true;
    }
    const nodes = container.querySelectorAll(".msg");
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      let role = "";
      let text = "";
      if (el && el.dataset) {
        if (typeof el.dataset.msgRole === "string") role = el.dataset.msgRole;
        if (typeof el.dataset.msgText === "string") text = el.dataset.msgText;
      }
      if (role === "" && el && typeof el.className === "string") {
        if (el.className.indexOf("user") !== -1) role = "user";
        else if (el.className.indexOf("assistant") !== -1) role = "assistant";
      }
      if (text === "" && el) text = el.textContent || "";
      const sig = role + "\u0000" + text.trim();
      seenSigs[sig] = (seenSigs[sig] || 0) + 1;
    }
    // Count-based signature dedupe: a keyless repeat ("ok" sent twice)
    // must survive once per extra copy beyond what the DOM already
    // shows. Presence-based filtering dropped every legitimate repeat.
    return messages.filter(function (m) {
      if (m && typeof m.key === "string" && m.key !== "") return !seenKeys[m.key];
      const role = m && typeof m.role === "string" ? m.role : "";
      const text = m && typeof m.text === "string" ? m.text : "";
      const sig = role + "\u0000" + text.trim();
      if (seenSigs[sig] > 0) { seenSigs[sig] -= 1; return false; }
      return true;
    });
  } catch (e) {
    return messages;
  }
}

// CHANGED: added optional opts.delta mode (append only messages not already
// on screen) and always write the fetched page into threadCache, so history
// is loaded once per thread instead of on every switch.
async function loadChat(offset, prepend, opts) {
  // M3: never read history with no chat selected — an untargeted /tg-chat
  // read returns whatever thread the browser currently has open.
  if (currentChat == null || String(currentChat) === "") {
    throw new Error("No chat selected");
  }
  const requestedChat = currentChat;
  const myGen = scrollGen;
  const delta = !!(opts && opts.delta === true);
  const params = new URLSearchParams();
  params.set("token", sessionToken);
  params.set("max", String(CHAT_PAGE_SIZE));
  params.set("offset", String(offset));
  if (currentChat) params.set("target", currentChat);
  if (opts && opts.fresh === true) params.set("fresh", "1");
  let res;
  try {
    // Round B (M7, same as fetchThreadsPage): a 403 here is an expired
    // session token, not a dead chat — re-auth once and retry instead of
    // showing a retry loop that can never succeed.
    res = await fetchWithReauth(function () {
      params.set("token", sessionToken);
      return "/tg-chat?" + params.toString();
    }, { cache: "no-store" });
  } catch (e) {
    // Round A: a failed history load is an inline, retryable error in
    // the chat — not a blank screen plus a toast.
    if (String(requestedChat) !== String(currentChat) || myGen !== scrollGen) return null;
    if (!prepend && !delta) showChatInlineError(e && e.message ? e.message : "Network error");
    throw e;
  }
  if (String(requestedChat) !== String(currentChat) || myGen !== scrollGen) return null;
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try { const j = await res.json(); msg = errMsg(j, msg); } catch (e) {}
    if (String(requestedChat) !== String(currentChat) || myGen !== scrollGen) return null;
    if (!prepend && !delta) showChatInlineError(msg);
    throw new Error(msg);
  }
  const data = await res.json();
  if (String(requestedChat) !== String(currentChat) || myGen !== scrollGen) return null;
  // Round A: the data arrived — the loading skeleton / stale empty /
  // stale inline error all come off before the real messages paint.
  if (!prepend) { try { clearChatOverlays(); } catch (e) {} }
  const messages = Array.isArray(data.messages) ? data.messages : [];
  const container = $("messages");
  // r7 (opts.replace): reconcile mode — the container holds a stale cached
  // paint, so wipe it and paint exactly what the server returned (a
  // delta append could never remove a message/thread the server no
  // longer has). Pending bubbles are re-rendered below, as before.
  const replace = !!(opts && opts.replace === true);
  // Scroll anchoring: replaceChildren() resets scrollTop, and the
  // near-bottom check after paint then reads the reset position, so
  // a user reading at the bottom landed halfway up the chat. Capture
  // intent BEFORE the wipe and restore after paint below.
  const appendWasNearBottom = shouldStickToBottom();
  const domSnapshotBeforeReplace = replace && container ? domMessagesSnapshot(container) : [];
  let replaceWasNearBottom = false;
  let replacePrevTop = 0;
  let replacePrevHeight = 0;
  if (replace && container) {
    try {
      replaceWasNearBottom = isNearBottom() || pinToBottom;
      replacePrevTop = container.scrollTop;
      replacePrevHeight = container.scrollHeight;
    } catch (e) {}
    container.replaceChildren();
  }
  let renderList = messages;
  if (replace) {
    // Stale-paint fix: merge server page monotonically over what is on
    // screen + cached, so stale payloads never delete a reply.
    const cachedEntry = getCachedThread(requestedChat);
    const localMsgs = mergeMonotonicMessages(
      cachedEntry && Array.isArray(cachedEntry.messages) ? cachedEntry.messages : [],
      domSnapshotBeforeReplace);
    renderList = mergeMonotonicMessages(localMsgs, messages);
  } else if (delta) {
    renderList = dedupeAgainstDom(container, messages);
  } else if (prepend) {
    renderList = dedupeAgainstDom(container, messages);
  }
  if (container) {
    const frag = document.createDocumentFragment();
    renderList.forEach(function (m) { frag.append(renderMessage(m)); });
    if (prepend && !delta && container.firstChild) {
      // Round 2: a prepend means the user went back in history (Load
      // older is the only prepend path now) — clear the pin first, so no
      // delayed re-scroll can yank them back down afterwards.
      pinToBottom = false;
      // Fix round, Bug 1: prepending older history grows scrollHeight
      // above the viewport — without compensation scrollTop stays put and
      // the message the user was reading jumps down out of view. Preserve
      // the viewport by shifting scrollTop by exactly the added height.
      // (Round 2: this compensation only works because #messages is now
      // a real scroll container — on the old document-scrolling layout
      // the scrollTop write below was a no-op and every prepend yanked
      // the view up by the prepended height. app.css sets
      // overflow-anchor: none on #messages so the browser's own scroll
      // anchoring does not double-apply the same shift.)
      let prevHeight = 0;
      let prevTop = 0;
      try { prevHeight = container.scrollHeight; prevTop = container.scrollTop; } catch (e) {}
      container.insertBefore(frag, container.firstChild);
      try { container.scrollTop = prevTop + (container.scrollHeight - prevHeight); } catch (e) {}
    } else {
      container.append(frag);
    }
  }
  // Round A: day separators, inserted once per load. The return value
  // is the net scrollHeight change: in the prepend case the new
  // separators sit above the viewport, so the same shift is added to
  // scrollTop to hold the message the user was reading steady.
  let sepDelta = 0;
  try { sepDelta = renderDateSeparators(); } catch (e) {}
  if (prepend && !delta && container && sepDelta !== 0) {
    try { container.scrollTop = container.scrollTop + sepDelta; } catch (e) {}
  }
  // Delta re-reads at offset 0 must not rewind paging or the Load-older
  // button: the full-history offset stays where the on-demand loads left it.
  if (!delta) {
    // Round 2: chatOffset counts how many newest messages we hold, so the
    // next on-demand older page starts exactly where we left off
    // (offset + page length), instead of assuming page-aligned loads.
    // A fully-overlapped page still advances it, so Load older can never
    // get stuck re-fetching the same offset.
    chatOffset = Math.max(chatOffset, offset + messages.length);
    const older = $("btn-older");
    if (older) {
      older.hidden = (offset + messages.length >= (data.count || 0)) || data.atTop === true || (offset + messages.length >= MAX_HISTORY_MESSAGES);
    }
  }
  // Fix round, Bug 1: a fresh open (freshOpen, or scrollToBottomPending
  // set by openThread) always scrolls to the newest message, settled.
  // Round 2: only while the pin still holds — if the user scrolled up
  // during the fetch, the open must NOT re-assert the pin and yank them
  // back down. A background refresh with the user scrolled up reading
  // history keeps the old near-bottom-only behaviour.
  // scrollToBottomPending is NOT cleared here: refreshThreadDelta clears
  // it (generation-guarded) once the opening delta refresh lands.
  if (!prepend) {
    if ((freshOpen || scrollToBottomPending) && pinToBottom) scrollToBottomSettled();
    else if (replace && replaceWasNearBottom) scrollToBottom();
    else if (replace && container) {
      // Reading history: restore the same relative position.
      try {
        const deltaH = container.scrollHeight - replacePrevHeight;
        container.scrollTop = Math.max(0, replacePrevTop + deltaH);
      } catch (e) {}
    }
    else if (appendWasNearBottom) scrollToBottom();
    freshOpen = false;
  }
  if (typeof data.threadUrl === "string" && data.threadUrl !== "") currentThreadUrl = data.threadUrl;
  lastChatData = data;
  // Fix round, Bug 4: retire pending sends only when the re-read echoes
  // them (see confirmPendingFromMessages) — the old text-match removal
  // ran on the same data, but nothing persisted the bubble, so an
  // un-echoed send was simply lost on the next reopen.
  if (!prepend) confirmPendingFromMessages(messages, renderList);
  try { refreshMessageStatuses(); } catch (e) {}
  // Always cache the full fetched page (not just the rendered delta) so the
  // entry accumulates complete history for instant re-opens.
  // r7: replace mode overwrites the entry wholesale instead of merging,
  // so a stale cached paint cannot survive a fresh server read.
  if (currentChat != null && String(currentChat) !== "") {
    if (replace) cacheThreadReplace(currentChat, renderList, data);
    else cacheThread(currentChat, messages, data);
  }
  // Fix round, Bug 4: re-render this thread's still-unconfirmed sends at
  // the bottom (a re-read that does not echo them yet must not drop them).
  // Prepend passes skip this: the pending bubbles are already on screen
  // at the bottom and must not be duplicated or moved.
  if (!prepend) {
    try { renderPendingForCurrentThread(messages); } catch (e) {}
  }
  // Round A: a thread with no messages at all gets a designed empty
  // state instead of a blank screen.
  if (!prepend) {
    try { maybeShowChatEmpty(); } catch (e) {}
  }
  // Round B: a search active while history loads (Load older, delta
  // refresh) must stay applied — loadChat re-renders the separators and
  // appends fresh bubbles unfiltered, which used to un-hide everything
  // mid-search and show separators again.
  try {
    const s = $("chat-search");
    if (s && String(s.value || "").trim() !== "") filterChatMessages(s.value);
  } catch (e) {}
  // Stale-paint fix: a stale serve kicked a server background refresh
  // but nothing repainted when it landed. Retry bounded with fresh=1
  // (bypasses stale serve) until a non-stale payload arrives; guards
  // drop the retry if the user switched chats meanwhile.
  if (data.stale === true && !prepend && !(opts && opts.fresh === true)) {
    const retries = (opts && typeof opts.staleRetries === "number") ? opts.staleRetries : 0;
    if (retries < 4) {
      const retryChat = requestedChat;
      const retryGen = myGen;
      setTimeout(function () {
        if (String(retryChat) !== String(currentChat) || retryGen !== scrollGen || streaming) return;
        loadChat(0, false, { replace: true, fresh: true, staleRetries: retries + 1 })
          .catch(function () {});
      }, 900 * (retries + 1));
    }
  }
  return data;
}

// Round 2: loadRemainingHistory is DELETED — it auto-paged up to 500
// messages (months of history) on every open and every background
// refresh, prepending pages while the user scrolled. Older history now
// loads only on demand, one page per tap, via loadOlderMessages() below.
// (The old function also consumed scrollToBottomPending with a final
// scroll; that job moved to refreshThreadDelta's generation-guarded
// clear, and to loadChat's pin-gated fresh-open scroll.)

// Round 2: the ONLY path that pages older history — one page per tap,
// never auto-paged on open or refresh. Pins the user off the bottom
// first (they are reading history now) so no delayed re-scroll can yank
// them back down; loadChat's prepend compensation holds the viewport
// steady instead.
async function loadOlderMessages() {
  pinToBottom = false;
  await loadChat(chatOffset, true);
}

// Delta-only refresh for the active thread — keeps the cached history and
// pulls just what changed, so a cached switch never re-pages /tg-chat.
// Round 2: never pages older history (that was the background yank: a
// refresh landing mid-scroll prepended up to 400 messages above the
// viewport). The fresh-open flag is cleared here, guarded by the open
// generation, so a stale delta can never clear a newer open's flag.
async function refreshThreadDelta(target) {
  if (!sessionToken || streaming) return false;
  if (String(target) !== String(currentChat)) return false;
  const myGen = scrollGen;
  try {
    await loadChat(0, false, { delta: true });
    if (myGen !== scrollGen || String(target) !== String(currentChat)) return false;
    return true;
  } catch (e) {
    showToast(e && e.message ? e.message : "Failed to refresh");
    return false;
  } finally {
    if (myGen === scrollGen) scrollToBottomPending = false;
  }
}

// r7: replace-mode refresh for the cached-paint path — pulls the newest
// page and overwrites the DOM + cache entry wholesale (loadChat
// {replace:true}), so a stale cached paint is reconciled against fresh
// server data instead of merely appended to. Same guards/throttle shape
// as refreshThreadDelta; returns false (not a throw) when it cannot run
// or the fetch fails, so init() can validate the painted thread.
async function refreshThreadReplace(target, opts) {
  if (!sessionToken || streaming) return false;
  if (String(target) !== String(currentChat)) return false;
  const myGen = scrollGen;
  try {
    // Stream-end reconcile passes fresh:true (must not accept stale);
    // switch reconcile stays SWR-fast and loadChat's stale retry
    // repaints fresh when the background refresh lands.
    await loadChat(0, false, { replace: true, fresh: !!(opts && opts.fresh === true) });
    if (myGen !== scrollGen || String(target) !== String(currentChat)) return false;
    return true;
  } catch (e) {
    return false;
  } finally {
    if (myGen === scrollGen) scrollToBottomPending = false;
  }
}

// Background prefetch of a thread into threadCache with no rendering
// and no touch to #messages/currentChat, so a later switch paints instantly.
// Round 2: prefetches ONLY the newest page. The old version paged the
// whole thread (up to 500 messages) per neighbour, contending with the
// foreground load through the slow driver; older history loads on demand.
async function fetchThreadIntoCache(target) {
  if (!sessionToken || target == null || String(target) === "") return false;
  try {
    const params = new URLSearchParams();
    params.set("token", sessionToken);
    params.set("max", String(CHAT_PAGE_SIZE));
    params.set("offset", "0");
    params.set("target", String(target));
    params.set("prefetch", "1"); // server refuses when driver busy
    const res = await fetch("/tg-chat?" + params.toString(), { cache: "no-store" });
    if (!res.ok) return false;
    const data = await res.json();
    const messages = Array.isArray(data.messages) ? data.messages : [];
    cacheThread(target, messages, data);
    return true;
  } catch (e) {
    return false;
  }
}

// Fold-in round, Bug 2: warm the cache for the chats around the current
// one so the next switch paints from cache. Candidates, in order:
// sidebar neighbours, the ACTIVE thread, then the last-read thread
// (which may differ from the opened one when the active thread won
// the restore). Capped at 3, fire-and-forget on 600ms timers.
function prefetchNeighbours(savedTarget) {
  try {
    if (streaming) return;
    if (!Array.isArray(firstPageChats) || firstPageChats.length === 0) return;
    let idx = -1;
    for (let i = 0; i < firstPageChats.length; i++) {
      const chat = firstPageChats[i];
      if (!chat) continue;
      if (String(threadTargetOf(chat)) === String(currentChat)) { idx = i; break; }
      if (currentThreadTitle && threadTitleOf(chat) === currentThreadTitle) { idx = i; break; }
    }
    if (idx < 0) return;
    const targets = [];
    function pushTarget(t) {
      if (t == null || String(t) === "") return;
      if (String(t) === String(currentChat)) return;
      if (targets.length >= 3) return;
      for (let i = 0; i < targets.length; i++) {
        if (String(targets[i]) === String(t)) return;
      }
      targets.push(t);
    }
    if (idx - 1 >= 0) pushTarget(threadTargetOf(firstPageChats[idx - 1]));
    if (idx + 1 < firstPageChats.length) pushTarget(threadTargetOf(firstPageChats[idx + 1]));
    // The ACTIVE thread (chat.active === true) may differ from the
    // current one — it is the thread with live browser activity.
    for (let i = 0; i < firstPageChats.length; i++) {
      const c = firstPageChats[i];
      if (c && c.active === true) {
        const at = threadTargetOf(c);
        if (at != null && String(at) !== String(currentChat)) pushTarget(at);
        break;
      }
    }
    // The last-read thread, when it is not the one that just opened.
    if (typeof savedTarget === "string" && savedTarget !== "") pushTarget(savedTarget);
    for (let i = 0; i < targets.length; i++) {
      const t = targets[i];
      const entry = getCachedThread(t);
      if (entry && isCacheComplete(entry)) continue;
      setTimeout(function () {
        fetchThreadIntoCache(t).catch(function () {});
      }, 600);
    }
  } catch (e) {}
}

// CHANGED: cached threads now paint synchronously from threadCache before the
// first await and refresh via delta in the background, so switching chats is
// instant instead of re-paging /tg-chat every time.
// Bridge Fix 1: resolve a sidebar target to the cache entry for the same
// thread. A bare title matches only on positive evidence — a title-only
// cache key, or the thread's URL — never an arbitrary entry. A miss is
// safe (openThread falls through to loadChat); a wrong hit is not.
function resolveCachedThread(target) {
  const direct = getCachedThread(target);
  if (direct) return { key: String(target), entry: direct };
  const t = String(target);
  const isBare = t.indexOf("://") === -1 && !t.startsWith("http");
  if (!isBare) return null;
  for (const k in threadCache) {
    const cand = threadCache[k];
    if (!cand) continue;
    if (typeof cand.threadUrl === "string" && cand.threadUrl !== "" &&
        currentThreadUrl && cand.threadUrl === currentThreadUrl) {
      return { key: k, entry: cand };
    }
    // r4: a URL-keyed entry is findable by bare title only through the
    // title recorded when it was cached — the key itself is a URL, and
    // the old `!cand.threadUrl` guard excluded exactly these entries.
    // (The URL branch above is near-dead in openThread: it nulls
    // currentThreadUrl just before calling this.)
    if (sameThreadTitle((typeof cand.title === "string" && cand.title !== "") ? cand.title : k, t)) {
      return { key: k, entry: cand };
    }
  }
  return null;
}

async function openThread(target, displayTitle) {
  // Round 2: every open (re)asserts the pin and starts a new scroll
  // generation, so delayed re-scrolls from a previous open are dead.
  pinToBottom = true;
  scrollGen++;
  const myGen = scrollGen;
  ensureMessagesScrollListener();
  // Round B: a search belongs to the previous thread's message list —
  // this open paints unfiltered, so a stale query + count would lie
  // over the new thread until the user retyped.
  try {
    const s = $("chat-search");
    if (s) s.value = "";
    const c = $("chat-search-count");
    if (c) c.textContent = "";
  } catch (e) {}
  if (target == null || String(target) === "") {
    // Genuinely new chat: explicit empty state, no history load. Loading
    // here would read whatever thread the browser currently has open.
    // Opening a null thread marks the next send as new and clears any pending adoption.
    pendingNewThread = true;
    adoptThreadAfterSend = false;
    currentChat = null;
    currentThreadTitle = "New chat";
    currentThreadUrl = null;
    chatOffset = 0;
    freshOpen = false;
    const msgs = $("messages");
    if (msgs) {
      msgs.replaceChildren();
      const empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "New chat — send a message to start.";
      msgs.append(empty);
    }
    const title = $("thread-title");
    if (title) title.textContent = "New chat";
    showView("chat");
    try { markOpenThread(); } catch (e) {}
    const older = $("btn-older");
    if (older) older.hidden = true;
    // Fix round, Bug 4: a send to a not-yet-adopted new thread lives in
    // the outbox under thread null — show it here instead of an empty
    // screen that implies the message never existed.
    try {
      if (renderPendingForCurrentThread([]) > 0) scrollToBottomSettled();
    } catch (e) {}
    return;
  }
  // Switching to a real thread abandons pending new-thread intent and pending adoption.
  pendingNewThread = false;
  adoptThreadAfterSend = false;
  currentChat = target;
  currentThreadTitle = displayTitle || target;
  currentThreadUrl = null;
  chatOffset = 0;
  freshOpen = true;
  // Round 3: move the open indicator to this thread immediately — the
  // list view keeps the mark even though the chat view is now showing.
  try { markOpenThread(); } catch (e) {}
  // Fix round, Bug 1: every open/reopen/thread switch ends at the newest
  // message (consumed by refreshThreadDelta's generation-guarded clear).
  scrollToBottomPending = true;
  const msgs = $("messages");
  if (msgs) msgs.replaceChildren();
  const title = $("thread-title");
  if (title) title.textContent = currentThreadTitle;
  showView("chat");
  const older = $("btn-older");
  if (older) older.hidden = true;
  const resolved = resolveCachedThread(target);
  const cached = resolved ? resolved.entry : null;
  const resolvedKey = resolved ? resolved.key : target;
  if (cached && Array.isArray(cached.messages) && cached.messages.length > 0) {
    // Synchronous paint: no await has happened yet, so zero /tg-chat fetches.
    const painted = renderCachedMessages(resolvedKey);
    // r4: renderCachedMessages sets currentChat to the cache key (a URL
    // when the entry is URL-keyed). Restore the target the user opened,
    // or refreshThreadReplace(target) below bails on its
    // target!==currentChat guard, the replace refresh never runs,
    // lastReplaceRefreshOk stays false, and the "Open" mark (set above
    // against the bare target) goes stale.
    currentChat = target;
    try { markOpenThread(); } catch (e) {}
    // Round 2: chatOffset counts held messages, so Load older continues
    // exactly where the cache ends instead of re-fetching from offset 0.
    if (painted > 0) chatOffset = Math.max(chatOffset, painted);
    // Switch path must not wait on CloudStorage or a full driver read:
    // cached paint is already on screen. Persist + reconcile run in
    // the background; generation guards in loadChat drop stale results
    // if the user switches again first.
    persistLastThread().catch(function () {});
    refreshThreadReplace(target).then(function (ok) {
      lastReplaceRefreshOk = ok;
    }).catch(function () { lastReplaceRefreshOk = false; });
    // Typing-bubble fix round 2: if a reply is already generating in this
    // thread (e.g. sent from Telegram), show the typing bubble on open
    // instead of leaving the user staring at stale history.
    try { paintBufferedStream(); } catch (e) {}
    tryReattachStream().catch(function () {});
    return;
  }
  // Round 2: load ONLY the newest page. Older history is on demand
  // (Load older) — auto-paging to 500 messages is what opened every chat
  // at months-old messages.
  // Round A: designed loading state — skeleton bubbles instead of a
  // blank screen while the first page fetches.
  try { showChatLoading(); } catch (e) {}
  await loadChat(0, false);
  if (myGen !== scrollGen) return;
  // Belt-and-braces: the open must end at the newest message. Gated on
  // the pin, so a user who scrolled during the fetch is not yanked.
  if (pinToBottom) scrollToBottomSettled();
  await persistLastThread();
  // Typing-bubble fix round 2: same rejoin check as the cached path above.
  tryReattachStream().catch(function () {});
}

function updateAttachChip() {
  const chip = $("attach-chip");
  if (!chip) return;
  if (!attachedFileName) {
    chip.replaceChildren();
    chip.hidden = true;
    return;
  }
  chip.replaceChildren();
  const span = document.createElement("span");
  span.textContent = "Attached: " + attachedFileName + " (" + attachedFileBytes + " bytes) — goes with your next message";
  const remove = document.createElement("button");
  remove.type = "button";
  remove.textContent = "Remove";
  remove.addEventListener("click", function () {
    attachedFileName = null;
    attachedFileBytes = 0;
    const fi = $("file-input");
    if (fi) fi.value = "";
    updateAttachChip();
  });
  chip.append(span, remove);
  chip.hidden = false;
}

function createStreamingBubble() {
  // Typing-bubble fix round 2: this is called ONLY when the first real
  // content chunk arrives (handleSseEvent), never at stream start — so
  // hideTypingBubble() here is correctly timed, and no empty bubble can
  // ever sit on screen while the reply is still being generated.
  const stick = shouldStickToBottom();
  hideTypingBubble();
  const msgs = $("messages");
  const div = document.createElement("div");
  div.className = "msg assistant streaming";
  div.dataset.msgRole = "assistant";
  const label = document.createElement("div");
  label.className = "role";
  label.textContent = BOT_NAMES[bot] || bot || "Assistant";
  const text = document.createElement("div");
  text.className = "msg-text";
  text.style.whiteSpace = "pre-wrap";
  const node = document.createTextNode("");
  text.append(node);
  div.append(label, text);
  if (msgs) msgs.append(div);
  attachMessageGestures(div);
  streamBubbleEl = div;
  streamTextEl = text;
  streamTextNode = node;
  if (stick) scrollToBottom();
}

function appendErrorBubble(text) {
  const msgs = $("messages");
  if (!msgs) return;
  const stick = shouldStickToBottom();
  const div = document.createElement("div");
  div.className = "msg assistant";
  const label = document.createElement("div");
  label.className = "role";
  label.textContent = BOT_NAMES[bot] || bot || "Assistant";
  const t = document.createElement("div");
  t.className = "msg-text";
  t.style.whiteSpace = "pre-wrap";
  t.textContent = text;
  div.append(label, t);
  msgs.append(div);
  attachMessageGestures(div);
  if (stick) scrollToBottom();
}

function finishStreaming() {
  try { cloudRemove(streamKey(bot)); } catch (e) {}
  streaming = false;
  activeStreamId = null;
  activeStreamChat = null;
  streamBufferedText = "";
  hideTypingBubble();
  if (streamBubbleEl) {
    // Typing-bubble fix round 2: a streaming bubble with no text must
    // never survive as an empty sliver (e.g. a stream that ended without
    // producing content) — remove it instead of leaving a blank pill.
    if (streamTextNode && !String(streamTextNode.nodeValue || "").trim()) {
      try { streamBubbleEl.remove(); } catch (e) {}
    } else {
      streamBubbleEl.classList.remove("streaming");
    }
  }
  streamBubbleEl = null;
  streamTextEl = null;
  streamTextNode = null;
  setStatus(null);
  setSendEnabled(true);
  try { checkApprovalsQuiet(); } catch (e) {}
}

// Round B (New chat, urgent 2): fill the pending-adoption record with
// the stream id once the turn starts, so a later finish path can look
// the thread URL up by stream.
function pendingAdoptionNoteStream(streamId) {
  try {
    const rec = pendingAdoptionRead();
    if (rec && streamId) {
      rec.stream_id = String(streamId);
      pendingAdoptionWrite(rec);
    }
  } catch (e) {}
}

// Round B (New chat, urgent 2): was this stream a new-thread send?
// Signals, strongest first: the pending-adoption record naming this
// stream id (written at send time); the stream record's own newThread
// flag (written by new clients); a null chat on the record (a send
// with no chat field is always a new-thread send — handleSend only
// omits chat when currentChat is null, and then newThread is true).
// A false positive is harmless: adoption only fires when the server
// actually issues a new_thread_url for this stream.
function streamWasNewThread(savedRec, streamId, serverChat) {
  try {
    const rec = pendingAdoptionRead();
    if (rec && streamId && rec.stream_id && String(rec.stream_id) === String(streamId)) return true;
  } catch (e) {}
  if (savedRec) {
    if (savedRec.newThread === true) return true;
    if (savedRec.chat == null) return true;
  }
  // serverChat null (known-absent) means the stream was registered with
  // no chat — a new-thread send. undefined means "unknown, don't infer".
  if (serverChat === null) return true;
  return false;
}

// Round B (New chat, urgent 2): resolve a new-thread adoption WITHOUT
// a done-event URL. The stream-status endpoint carries new_thread_url
// for a finished stream (server fix in tg_miniapp.py — the field is on
// the record but was not in the payload). prefetchedStatus lets a
// caller that already fetched the status reuse it instead of fetching
// again. Returns the thread URL string, or null. Never throws.
async function resolvePendingAdoption(prefetchedStatus) {
  try {
    let data = prefetchedStatus || null;
    if (!data || typeof data.new_thread_url !== "string" || data.new_thread_url === "") {
      const rec = pendingAdoptionRead();
      const sid = (rec && rec.stream_id) || activeStreamId;
      if (!sid || !sessionToken) return null;
      const res = await fetchWithReauth(function () {
        return "/tg-stream-status?token=" + enc(sessionToken) + "&stream_id=" + enc(sid);
      }, { cache: "no-store" });
      if (!res.ok) return null;
      data = await res.json().catch(function () { return {}; });
    }
    if (data && typeof data.new_thread_url === "string" && data.new_thread_url !== "") {
      return data.new_thread_url;
    }
    return null;
  } catch (e) { return null; }
}

// Round B (New chat, urgent 2): adopt via the status endpoint when the
// done event carried no URL. Fire-and-forget: adoption itself is async
// and the UI must never block on it. The pending-adoption record is
// cleared by adoptCurrentThreadIdentity on success; on failure it
// stays, so a later boot can still resolve it (within its TTL).
function adoptFromPending(prefetchedStatus) {
  resolvePendingAdoption(prefetchedStatus).then(function (url) {
    if (!url) return;
    try { adoptCurrentThreadIdentity(url); } catch (e) {}
  }).catch(function () {});
}

function finalizeTurn(doneEvent) {
  if (optimisticBubbleEl) {
    const pid = optimisticBubbleEl.dataset ? optimisticBubbleEl.dataset.pendingId : null;
    if (pid) {
      // Fix round, Bug 4: the turn ending confirms the send reached the
      // server, so the outbox record moves to "sent" — but it is NOT
      // retired here. Only a /tg-chat re-read echoing the message retires
      // it (confirmPendingFromMessages); deleting the record at turn end
      // was one of the ways a sent message vanished on reopen.
      markPendingStatus(pid, "sent");
    }
    delete optimisticBubbleEl.dataset.optimistic;
    optimisticBubbleEl = null;
    optimisticText = null;
  }
  refreshMessageStatuses();
  // Reconcile the finished reply from the server read so a reply that
  // streamed while the user was in another chat (buffered, unrendered)
  // still loads here, exactly once (replace render dedupes).
  if (!adoptThreadAfterSend && currentChat != null && String(currentChat) !== "") {
    try { refreshThreadReplace(currentChat, { fresh: true }).catch(function () {}); } catch (e) {}
  }
  if (adoptThreadAfterSend) {
    adoptThreadAfterSend = false;
    const url = doneEvent && doneEvent.new_thread_url;
    if (typeof url === "string" && url !== "") {
      try { adoptCurrentThreadIdentity(url); } catch (e) {}
    } else {
      // Round B (New chat, urgent 2): the turn finished but the done
      // event carried no URL — the status-poll finish, a re-attached
      // stream, or a shim that never emitted one. Do NOT drop the
      // adoption here (the old code did exactly that: finalizeTurn()
      // with no event adopted nothing and the new chat was lost).
      // Resolve the URL from the stream status instead.
      try { adoptFromPending(doneEvent && typeof doneEvent === "object" ? doneEvent : null); } catch (e) {}
    }
  }
}

function streamRenderAllowed() {
  if (activeStreamChat == null || String(activeStreamChat) === "") return true;
  return streamThreadMatches(String(activeStreamChat), currentChat, currentThreadTitle);
}
function paintBufferedStream() {
  if (!streamBufferedText || !streamRenderAllowed()) return;
  if (!streamBubbleEl) createStreamingBubble();
  if (streamTextNode) streamTextNode.nodeValue += streamBufferedText;
  streamBufferedText = "";
}
function handleSseEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  if (typeof ev.seq === "number") lastSeq = Math.max(lastSeq, ev.seq);
  if (ev.kind === "ping") return;
  if (ev.kind === "error") {
    const msg = ev.error != null ? String(ev.error) : "Stream error";
    if (!streamRenderAllowed()) {
      showToast(msg);
      adoptThreadAfterSend = false;
      finishStreaming();
      return;
    }
    if (streamTextNode) {
      if (streamTextNode.nodeValue) streamTextNode.nodeValue += "\n";
      streamTextNode.nodeValue += msg;
    } else {
      appendErrorBubble(msg);
    }
    showToast(msg);
    adoptThreadAfterSend = false;
    finishStreaming();
    refreshMessageStatuses();
    return;
  }
  if (ev.kind === "done" && typeof ev.seq === "undefined") {
    finishStreaming();
    finalizeTurn(ev);
    return;
  }
  if (ev.kind === "done") {
    // M4: a done event with a seq but no new_thread_url is the normal
    // end of a turn in an existing thread — it must still finish the
    // stream and run finalizeTurn. Previously this branch returned
    // without finishing, leaving Send disabled until the status poll
    // rescued it (or forever, if the poll also missed it).
    finishStreaming();
    finalizeTurn(ev);
    return;
  }
  if (ev.kind === "content") {
    if (!streamRenderAllowed()) {
      if (typeof ev.content === "string") streamBufferedText += ev.content;
      return;
    }
    paintBufferedStream();
    const stick = shouldStickToBottom();
    if (typeof ev.content === "string" && ev.content !== "") {
      // Typing-bubble fix round 2: the streaming bubble is created lazily
      // on the first real chunk — before this, the typing bubble is the
      // only waiting indicator, so the user never sees an empty bubble.
      // An empty-string chunk must not create (or swap in) a bubble.
      if (!streamBubbleEl) createStreamingBubble();
      if (streamTextNode) streamTextNode.nodeValue += ev.content;
    }
    if (stick) scrollToBottom();
  }
}

async function checkStreamStatus() {
  try {
    const res = await fetchWithReauth(function () {
      return "/tg-stream-status?token=" + enc(sessionToken) + "&stream_id=" + enc(activeStreamId);
    }, { cache: "no-store" });
    if (!res.ok) {
      // Round B: a failed status poll is a dropped connection, not a
      // finished stream — reconnect with backoff instead of silently
      // killing the turn (the old code finished the stream here, so the
      // typing bubble vanished and no reply ever arrived).
      scheduleStreamReconnect();
      return;
    }
    const data = await res.json().catch(function () { return {}; });
    if (data.done && data.error) {
      if (streamTextNode) {
        if (streamTextNode.nodeValue) streamTextNode.nodeValue += "\n";
        streamTextNode.nodeValue += String(data.error);
      }
      showToast(String(data.error));
      adoptThreadAfterSend = false;
      finishStreaming();
      refreshMessageStatuses();
      return;
    }
    if (data.done) {
      if (typeof data.seq === "number" && data.seq > lastSeq) {
        await consumeStream();
        return;
      }
      finishStreaming();
      // Round B (New chat, urgent 2): the status payload carries
      // new_thread_url (server fix) — pass it through so a turn that
      // finishes here still adopts. The old bare finalizeTurn() call
      // adopted nothing, which is how a new chat was lost when the SSE
      // connection dropped and the turn finished on the poll.
      finalizeTurn(data);
      return;
    }
    scheduleStreamReconnect();
  } catch (e) {
    finishStreaming();
  }
}

async function consumeStream() {
  if (!activeStreamId) return;
  const url = streamUrl("", sessionToken, activeStreamId, lastSeq);
  try {
    const res = await fetch(url, { cache: "no-store" });
    if (res.status === 410) {
      showToast("Stream gone");
      finishStreaming();
      return;
    }
    if (res.status === 403) {
      if (!reauthAttempted) {
        reauthAttempted = true;
        try {
          await authenticate();
          await consumeStream();
        } catch (e) {
          showError("Couldn’t verify Telegram login", e && e.message ? e.message : String(e));
          finishStreaming();
        }
        return;
      }
      showError("Couldn’t verify Telegram login", "Session expired");
      finishStreaming();
      return;
    }
    if (!res.ok) {
      showToast("HTTP " + res.status);
      finishStreaming();
      return;
    }
    if (!res.body) {
      finishStreaming();
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    while (true) {
      let read;
      try {
        read = await reader.read();
      } catch (e) {
        throw e;
      }
      if (read.done) break;
      buffer += decoder.decode(read.value, { stream: true });
      const parsed = extractSseEvents(buffer);
      buffer = parsed.rest;
      for (let i = 0; i < parsed.events.length; i++) {
        handleSseEvent(parsed.events[i]);
        if (!streaming) {
          try { reader.cancel(); } catch (e) {}
          return;
        }
      }
    }
    buffer += decoder.decode();
    const parsed = extractSseEvents(buffer);
    for (let i = 0; i < parsed.events.length; i++) handleSseEvent(parsed.events[i]);
    if (streaming) await checkStreamStatus();
  } catch (e) {
    scheduleStreamReconnect();
  }
}

async function handleSend(promptOverride, opts) {
  if (streaming) return;
  const input = $("prompt-input");
  let prompt = "";
  let clearInput = true;
  if (typeof promptOverride === "string" && promptOverride !== "") {
    prompt = promptOverride;
    clearInput = false;
  } else {
    prompt = input && input.value ? input.value.trim() : "";
  }
  if (!prompt && !attachedFileName) return;
  // Defense-in-depth: a null currentChat with no pending new-thread intent
  // means no chat is selected - refuse instead of sending with no chat
  // field. The normal new-chat flow (openThread(null) sets
  // pendingNewThread) still sends.
  if (currentChat == null && !pendingNewThread) {
    showToast("No chat selected - open a chat or start a new one first");
    return;
  }
  // M2: a digits-only currentChat is a sidebar index, not a thread
  // address — refuse instead of sending an index the backend would
  // resolve against a reordered sidebar.
  if (currentChat != null && /^\d+$/.test(String(currentChat))) {
    showToast("That chat couldn't be identified — reopen it from the thread list first");
    return;
  }
  const msgs = $("messages");
  // Round A: sending clears any empty / error overlay in the chat.
  try { clearChatOverlays(); } catch (e) {}
  // Fix round, Bug 4: persist FIRST, before any fetch. A retry reuses the
  // same record (opts.pendingId) instead of creating a duplicate.
  let pendingId = opts && opts.pendingId ? String(opts.pendingId) : null;
  let pendingRec = pendingId ? getPending(pendingId) : null;
  if (prompt && !pendingRec) {
    pendingRec = {
      id: newPendingId(),
      thread: currentChat == null ? null : String(currentChat),
      title: currentThreadTitle || null,
      text: prompt,
      ts: Date.now(),
      status: "sending",
      echoBaseline: countRenderedUserText(prompt)
    };
    upsertPending(pendingRec);
    pendingId = pendingRec.id;
  } else if (pendingRec) {
    pendingRec.status = "sending";
    pendingRec.ts = Date.now();
    upsertPending(pendingRec);
  }
  if (msgs) {
    if (prompt) {
      // A retry reuses the failed bubble in place (status back to
      // Sending…, Retry button removed by retryPendingSend) instead of
      // appending a second bubble for the same send.
      const existing = pendingId ? findPendingBubble(pendingId) : null;
      if (existing) {
        optimisticBubbleEl = existing;
        optimisticText = prompt;
      } else {
        const bubble = renderMessage({ role: "user", text: prompt, status: "Sending…" });
        if (bubble) {
          bubble.dataset.optimistic = "1";
          if (pendingId) {
            bubble.dataset.pendingId = pendingId;
            bubble.dataset.msgKey = "pending:" + pendingId;
          }
        }
        msgs.append(bubble);
        optimisticBubbleEl = bubble;
        optimisticText = prompt;
      }
    } else {
      msgs.append(renderMessage({ role: "user", text: prompt }));
    }
  }
  if (input && clearInput) {
    input.value = "";
    autoGrow(input);
  }
  // A null currentChat means "new chat" — without new_thread the send would hit whatever thread the browser has open (the ambient thread).
  const newThread = pendingNewThread || currentChat == null;
  pendingNewThread = false;
  // Round B (New chat, urgent 2): the adoption record is written BEFORE
  // any fetch, so the new thread can be recovered even if the app closes
  // mid-stream, mid-adoption, or before the done event ever arrives.
  // The stream id is filled in once the turn starts (below).
  if (newThread && prompt) {
    try { pendingAdoptionWrite({ stream_id: null, prompt: prompt, ts: Date.now() }); } catch (e) {}
  }
  attachedFileName = null;
  attachedFileBytes = 0;
  updateAttachChip();
  setSendEnabled(false);
  streaming = true;
  activeStreamChat = currentChat == null ? null : String(currentChat);
  streamBufferedText = "";
  showTypingBubble();
  const body = { token: sessionToken, prompt: prompt };
  if (currentChat !== null && currentChat !== undefined) body.chat = currentChat;
  if (newThread) body.new_thread = true;
  reauthAttempted = false;
  reconnectAttempts = 0;
  // M7: one re-auth-and-retry when the session token expired while idle.
  async function startStreamOnce(payload) {
    let res = await fetch("/tg-stream-start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      cache: "no-store"
    });
    if (res.status === 403 && !reauthAttempted) {
      reauthAttempted = true;
      await authenticate();
      const retryBody = Object.assign({}, payload, { token: sessionToken });
      res = await fetch("/tg-stream-start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(retryBody),
        cache: "no-store"
      });
    }
    return res;
  }
  try {
    const res = await startStreamOnce(body);
    const data = await res.json().catch(function () { return {}; });
    if (res.status === 409) {
      // M5: a 409 means a turn is already running for this bot+user — but
      // not necessarily in THIS thread. Join it only when the running
      // stream names this thread (or names nothing); if it belongs to
      // another thread, refuse to paint its reply here.
      let joinable = true;
      try {
        const activeRes = await fetch("/tg-stream-active?token=" + enc(sessionToken), { cache: "no-store" });
        if (activeRes.ok) {
          const active = await activeRes.json().catch(function () { return {}; });
          if (active && active.active === true && typeof active.chat === "string" && active.chat !== "") {
            joinable = streamThreadMatches(active.chat, currentChat, currentThreadTitle);
          }
        }
      } catch (e) {
        joinable = true; // verification unavailable: keep prior join behaviour
      }
      if (!joinable) {
        showToast("A reply is already running in another chat — open that chat to see it");
        haptic("notification", "warning");
        // Fix round, Bug 4: the send did not land, but the message must
        // not vanish — mark it Failed with Retry instead of dropping it.
        if (pendingId) failPendingSend(pendingId, "Not sent — reply running elsewhere");
        else if (optimisticBubbleEl) {
          setBubbleStatus(optimisticBubbleEl, "Not sent — reply running elsewhere");
          optimisticBubbleEl = null;
          optimisticText = null;
        }
        adoptThreadAfterSend = false;
        finishStreaming();
        return;
      }
      if (!data.stream_id) {
        // Round B: a 409 whose body carries no stream id cannot be
        // joined — consumeStream returns immediately with no
        // activeStreamId and nothing ever finishes the turn, so Send
        // stayed disabled and the bubble stuck on "Sending…" forever.
        // Fail the send with Retry instead.
        if (pendingId) failPendingSend(pendingId, "Failed to send");
        else if (optimisticBubbleEl) {
          setBubbleStatus(optimisticBubbleEl, "Failed to send");
          optimisticBubbleEl = null;
          optimisticText = null;
        }
        showToast("A reply is already running, but it couldn't be joined — try again");
        haptic("notification", "error");
        adoptThreadAfterSend = false;
        finishStreaming();
        return;
      }
      activeStreamId = data.stream_id;
      lastSeq = 0;
      // Round B: joining a running turn in a brand-new thread still has
      // to adopt the thread when it ends — the old code only set
      // adoptThreadAfterSend on the fresh-start path, so a 409 join left
      // the new chat unadopted and the next send started yet another
      // new thread.
      adoptThreadAfterSend = newThread;
      if (newThread) pendingAdoptionNoteStream(data.stream_id);
      showToast("A reply is already running — joining it");
      // Typing-bubble fix round 2: do NOT create the streaming bubble
      // here — the typing bubble (shown at send) stays up until the first
      // content chunk creates it (handleSseEvent).
      consumeStream();
      return;
    }
    if (!res.ok) {
      const msg = data.message || data.error || res.statusText || "Request failed";
      // Fix round, Bug 4: keep the bubble, mark it Failed, offer Retry.
      // The old code stamped the status and nulled the refs, so the
      // message survived only until the next reopen wiped the DOM.
      if (pendingId) failPendingSend(pendingId, "Failed to send");
      else if (optimisticBubbleEl) {
        setBubbleStatus(optimisticBubbleEl, "Failed to send");
        optimisticBubbleEl = null;
        optimisticText = null;
      }
      appendErrorBubble(msg);
      showToast(msg);
      haptic("notification", "error");
      adoptThreadAfterSend = false;
      finishStreaming();
      return;
    }
    activeStreamId = data.stream_id;
    lastSeq = 0;
    adoptThreadAfterSend = newThread;
    if (newThread) pendingAdoptionNoteStream(data.stream_id);
    haptic("impact", "light");
    // The server accepted the prompt: the send is confirmed as sent.
    // The outbox record still retires only on a /tg-chat echo.
    if (pendingId) {
      markPendingStatus(pendingId, "sent");
      if (optimisticBubbleEl) setBubbleStatus(optimisticBubbleEl, "Sent");
    }
    try {
      // Round B (New chat, urgent 2): the stream record carries
      // newThread so a reopen-while-streaming can restore the adoption
      // intent — without it, tryReattachStream rejoins the reply into
      // whatever thread was restored and the done event adopts nothing.
      cloudSet(streamKey(bot), JSON.stringify({ stream_id: activeStreamId, chat: currentChat, title: currentThreadTitle || null, ts: Date.now(), newThread: newThread }));
    } catch (e) {}
    // Typing-bubble fix round 2: do NOT create the streaming bubble here.
    // The typing bubble stays visible for the whole generation wait; the
    // streaming bubble is created lazily by handleSseEvent on the first
    // real content chunk. Creating it here is what left a 36x26px empty
    // sliver on screen for the entire time-to-first-token.
    consumeStream();
  } catch (e) {
    const msg = e && e.message ? e.message : "Network error";
    // Fix round, Bug 4: same as the !res.ok path — Failed + Retry, never
    // a silent drop.
    if (pendingId) failPendingSend(pendingId, "Failed to send");
    else if (optimisticBubbleEl) {
      setBubbleStatus(optimisticBubbleEl, "Failed to send");
      optimisticBubbleEl = null;
      optimisticText = null;
    }
    appendErrorBubble(msg);
    showToast(msg);
    haptic("notification", "error");
    adoptThreadAfterSend = false;
    finishStreaming();
  }
}

function setBubbleStatus(el, statusText) {
  if (!el) return;
  let statusEl = null;
  for (let i = 0; i < el.children.length; i++) {
    if (el.children[i].className === "msg-status") {
      statusEl = el.children[i];
      break;
    }
  }
  if (!statusText) {
    if (statusEl) statusEl.remove();
    return;
  }
  if (!statusEl) {
    statusEl = document.createElement("div");
    statusEl.className = "msg-status";
    el.append(statusEl);
  }
  statusEl.textContent = statusText;
}

function refreshMessageStatuses() {
  try {
    const msgs = $("messages");
    if (!msgs) return;
    const collected = [];
    for (let i = 0; i < msgs.children.length; i++) {
      const child = msgs.children[i];
      // Round B: the typing bubble is a waiting indicator, not a reply —
      // collecting it as an assistant message made the latest user
      // bubble read "Replied" while the reply was still generating.
      if (child && child.classList && (child.classList.contains("typing") || child.classList.contains("msg-skeleton"))) continue;
      const role = child && child.dataset ? child.dataset.msgRole : "";
      if (role === "user" || role === "assistant") collected.push(child);
    }
    const roles = collected.map(function (child) {
      return { role: child.dataset.msgRole };
    });
    const statuses = deriveMessageStatuses(roles);
    // Round A, iMessage-style: the Replied / Awaiting-reply state is
    // shown under the LATEST user message only — earlier ones are
    // implicitly answered by what followed. There is no server read
    // receipt; the text stays the honest Replied/Awaiting proxy, just
    // no longer repeated under every bubble.
    let lastUser = -1;
    collected.forEach(function (child, i) {
      if (child.dataset.msgRole === "user") lastUser = i;
    });
    collected.forEach(function (child, i) {
      if (child.dataset.msgRole !== "user") return;
      if (child.dataset.optimistic === "1") return;
      // Fix round, Bug 4: a failed send keeps its "Failed to send" status
      // and Retry button — deriving Replied/Awaiting here would erase it.
      if (child.dataset.pendingStatus === "failed") return;
      if (i !== lastUser) { setBubbleStatus(child, null); return; }
      setBubbleStatus(child, statuses[i]);
    });
  } catch (e) {}
}

async function adoptCurrentThreadIdentity(newThreadUrl) {
  try {
    if (!sessionToken) return;
    // M4: adopt ONLY the URL carried on the SSE done event. The old
    // fallback — an untargeted /tg-chat re-read — adopts whatever thread
    // the browser happens to have open if the shim ever ignored
    // x-muse-thread: new, which is exactly the wrong-thread bug. With no
    // server URL there is nothing safe to adopt: keep currentChat.
    const threadUrl = (typeof newThreadUrl === "string" && newThreadUrl !== "") ? newThreadUrl : null;
    if (!threadUrl) return;
    currentChat = threadUrl;
    // Round B (New chat, urgent 2): persist FIRST, before the slow
    // /tg-chats lookups below. Adoption used to persist last, so an app
    // close during those fetches lost the thread entirely. The title is
    // a prompt-derived fallback until the list lookup finds the real
    // one — restore trusts the URL itself (see pickRestoreTarget), so
    // the title is display-only here.
    if (!currentThreadTitle || currentThreadTitle === "New chat") {
      try {
        const rec = pendingAdoptionRead();
        if (rec && typeof rec.prompt === "string" && rec.prompt.trim() !== "") {
          currentThreadTitle = rec.prompt.trim().slice(0, 60);
          const el0 = $("thread-title");
          if (el0) el0.textContent = currentThreadTitle;
        }
      } catch (e) {}
    }
    try { await persistLastThread(); } catch (e) {}
    try { pendingAdoptionClear("adopt"); } catch (e) {}
    // Fix round, Bug 4: sends made before adoption live in the outbox
    // under thread null — re-key them to the adopted thread so they keep
    // rendering in this thread and retire on its server echo.
    try {
      const all = readPendingSync();
      let changed = false;
      for (let i = 0; i < all.length; i++) {
        if (all[i] && all[i].thread == null) { all[i].thread = threadUrl; changed = true; }
      }
      if (changed) writePendingSync(all);
    } catch (e) {}
    try { await loadThreads(); } catch (e) {}
    let found = null;
    try {
      const r2 = await fetch("/tg-chats?token=" + enc(sessionToken) + "&limit=100&offset=0", { cache: "no-store" });
      if (r2.ok) {
        const d2 = await r2.json().catch(function () { return {}; });
        const chats = Array.isArray(d2 && d2.chats) ? d2.chats : [];
        const m = String(threadUrl).match(/\/thread\/([0-9a-f-]{36})/i);
        const uuid = m ? m[1] : null;
        for (let i = 0; i < chats.length; i++) {
          const c = chats[i];
          if (!c) continue;
          if (c.url === threadUrl || (uuid && c.id === uuid)) {
            found = c;
            break;
          }
        }
        if (found && found.title != null) {
          currentThreadTitle = threadTitleOf(found);
          const el = $("thread-title");
          if (el) el.textContent = currentThreadTitle;
          try { await persistLastThread(); } catch (e) {}
        }
      }
    } catch (e) {}
    // Round B (New chat, urgent 2): the sidebar may not have indexed
    // the new thread yet, so the Threads list can miss it right after
    // the turn even though adoption succeeded. One delayed re-load
    // picks it up once the sidebar catches up.
    if (!found) {
      setTimeout(function () {
        try { loadThreads(); } catch (e) {}
      }, 4000);
    }
    // Round B (screenshot bug 4): adoption turns the new chat into a
    // real thread — the New chat button and subtitle come back.
    try { updateNewChatButton(); } catch (e) {}
  } catch (e) {}
}

// Round B (New chat): tryReattachStream is called twice on boot —
  // fire-and-forget from openThread AND awaited from init — so without
  // a guard two re-attaches run at once: two SSE consumers replaying
  // the same chunks (the reply text doubles in the bubble) and two
  // openThread(null) calls racing (the sent bubble flickers away and
  // the adoption flag gets reset). The second call is a no-op while
  // one is in flight; the `streaming` check above covers the window
  // after the first one has finished setup.
let reattachInFlight = false;
async function tryReattachStream() {
  if (reattachInFlight) return false;
  reattachInFlight = true;
  try {
    return await tryReattachStreamInner();
  } finally {
    reattachInFlight = false;
  }
}
async function tryReattachStreamInner() {
  if (!sessionToken || streaming) return false;
  // Only re-attach into a thread whose history actually loaded: if init()'s
  // open failed, currentChat may still name the attempted target while the
  // view is empty, and a stream bubble there would be misleading.
  if (!lastChatData) return false;
  try {
    const res = await fetchWithReauth(function () {
      return "/tg-stream-active?token=" + enc(sessionToken);
    }, { cache: "no-store" });
    if (res.ok) {
      let data = {};
      try { data = await res.json(); } catch (e) { data = {}; }
      if (data && data.active === true && data.stream_id) {
        if (!streamThreadMatches(data.chat, currentChat, currentThreadTitle)) {
          return false;
        }
        activeStreamId = data.stream_id;
        lastSeq = 0;
        // Round B (New chat, urgent 2): a fresh page load has
        // adoptThreadAfterSend=false, so a re-attached new-thread turn
        // used to finish without adopting — the reply painted into the
        // restored (old) thread and the new thread was lost. Restore the
        // intent here: the server record's null chat (or the saved
        // record / pending-adoption record) says this stream created a
        // new thread, so its done event must adopt it.
        if (streamWasNewThread(null, data.stream_id, data.chat)) {
          pendingAdoptionNoteStream(data.stream_id);
          // The restored thread is the wrong view for this reply — the
          // turn created a new thread. Show the new-chat view (with the
          // sent message from the outbox) so the reply streams into it
          // instead of into the old thread's history.
          try { await openThread(null); } catch (e) {}
          // Set AFTER openThread(null): it resets adoptThreadAfterSend
          // to false (a fresh new-chat open has no adoption intent yet),
          // and setting it before the open was silently dropping the
          // adoption for every re-attached new-thread turn.
          adoptThreadAfterSend = true;
        }
        streaming = true;
        activeStreamChat = data.chat != null ? String(data.chat) : (currentChat == null ? null : String(currentChat));
        setStatus("Rejoining reply…");
        // Typing-bubble fix round 2: show the typing bubble while
        // rejoining — the streaming bubble is created lazily on the first
        // content chunk, never empty.
        showTypingBubble();
        consumeStream();
        return true;
      }
      if (data && data.active === false) {
        try { await cloudRemove(streamKey(bot)); } catch (e) {}
        return false;
      }
    }
  } catch (e) {}
  try {
    // r7: init() already batched this CloudStorage read with the
    // last-thread read — reuse it instead of a second round-trip. The
    // prefetch is consumed once and expires after 120 s, so a later
    // re-attach (e.g. after backgrounding) re-reads live as before.
    let savedRaw = null;
    if (prefetchedStreamRaw && Date.now() - prefetchedStreamRaw.at < 120000) {
      savedRaw = prefetchedStreamRaw.raw;
    } else {
      savedRaw = await cloudGet(streamKey(bot));
    }
    prefetchedStreamRaw = null;
    let saved = null;
    try { saved = savedRaw ? JSON.parse(savedRaw) : null; } catch (e) { saved = null; }
    if (!saved || !saved.stream_id) return false;
    if (!streamThreadMatches(saved.chat, currentChat, currentThreadTitle)) {
      return false;
    }
    const res2 = await fetchWithReauth(function () {
      return "/tg-stream-status?token=" + enc(sessionToken) + "&stream_id=" + enc(saved.stream_id);
    }, { cache: "no-store" });
    if (!res2.ok) {
      try { await cloudRemove(streamKey(bot)); } catch (e) {}
      return false;
    }
    let data2 = {};
    try { data2 = await res2.json(); } catch (e) { data2 = {}; }
    if (data2 && data2.done === true) {
      try { await cloudRemove(streamKey(bot)); } catch (e) {}
      // Round B (New chat, urgent 2): the turn finished while the app
      // was closed. The old code dropped it silently here — no
      // finalize, no adoption. Resolve the thread from the status
      // payload (it carries new_thread_url after the server fix).
      if (streamWasNewThread(saved, saved.stream_id, undefined)) {
        try { adoptFromPending(data2); } catch (e) {}
      }
      return false;
    }
    // Round B (New chat, urgent 2): same adoption-intent restore as the
    // /tg-stream-active path above — a re-attached new-thread turn must
    // adopt when it ends, and its reply belongs in the new-chat view,
    // not the restored thread's history. activeStreamId is set first:
    // the rejoin keep-condition in renderPendingForCurrentThread needs
    // it to recognise this send's outbox record as live, not stale.
    activeStreamId = saved.stream_id;
    lastSeq = 0;
    if (streamWasNewThread(saved, saved.stream_id, undefined)) {
      pendingAdoptionNoteStream(saved.stream_id);
      try { await openThread(null); } catch (e) {}
      // Set AFTER openThread(null) — see the /tg-stream-active path
      // above: openThread(null) resets this flag.
      adoptThreadAfterSend = true;
    }
    streaming = true;
    activeStreamChat = saved.chat != null ? String(saved.chat) : (currentChat == null ? null : String(currentChat));
    setStatus("Rejoining reply…");
    // Typing-bubble fix round 2: show the typing bubble while rejoining —
    // the streaming bubble is created lazily on the first content chunk.
    showTypingBubble();
    consumeStream();
    return true;
  } catch (e) {
    return false;
  }
}

// CHANGED: refresh uses the delta path when the thread is cached instead of
// clearing the DOM and re-loading history; throttle and guards unchanged.
// Round 2: the uncached branch reloads ONLY the newest page, never the
// full history — a background refresh must never move the user's scroll
// position, and a wiped DOM has no position to preserve anyway.
async function refreshCurrentThread() {
  if (Date.now() - lastHistoryRefreshAt < 10000) return;
  if (!sessionToken || streaming || currentChat == null || String(currentChat) === "") return;
  lastHistoryRefreshAt = Date.now();
  try {
    // Round B: one path for both branches. The old uncached branch wiped
    // #messages and reloaded the newest page whenever the 30-min cache
    // expired mid-session — a visibilitychange refresh landing while the
    // user had scrolled up to read history yanked them back to the
    // bottom and blinked the whole list. A delta refresh appends only
    // what is new (deduped against the DOM) and keeps the scroll
    // position and the DOM intact; with an empty DOM it paints the full
    // page, so nothing is lost either way.
    await refreshThreadDelta(currentChat);
    refreshMessageStatuses();
    // Typing-bubble fix round 2: a reply may have started while the app
    // was backgrounded (e.g. sent from Telegram) — if a stream is now
    // active in this thread, show the typing bubble on return.
    try { await tryReattachStream(); } catch (e) {}
  } catch (e) {
    showToast(e && e.message ? e.message : "Failed to load");
  }
}

async function loadMedia() {
  const list = $("media-list");
  if (list) list.replaceChildren();
  const params = new URLSearchParams();
  params.set("token", sessionToken);
  params.set("download", "1");
  if (currentChat) params.set("target", currentChat);
  if (opts && opts.fresh === true) params.set("fresh", "1");
  const res = await fetchWithReauth(function () {
    params.set("token", sessionToken);
    return "/tg-media?" + params.toString();
  }, { cache: "no-store" });
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try {
      const j = await res.json();
      msg = errMsg(j, msg);
    } catch (e) {}
    throw new Error(msg);
  }
  const data = await res.json();
  if (!list) return 0;
  const downloads = data && data.downloads && Array.isArray(data.downloads.saved) ? data.downloads.saved : [];
  let count = 0;
  if (downloads.length > 0) {
    downloads.forEach(function (entry) {
      if (entry && entry.file && !entry.error) {
        count++;
        const base = mediaBasename(entry.file);
        const href = "/tg-media-file?token=" + enc(sessionToken) + "&name=" + enc(base);
        const text = base + " (" + entry.bytes + " bytes)";
        if (isAudioUrl("/" + base)) {
          const wrapper = document.createElement("div");
          wrapper.className = "media-audio";
          const audio = document.createElement("audio");
          audio.controls = true;
          audio.preload = "none";
          audio.className = "audio-player";
          audio.src = href;
          const mediaBtn = document.createElement("button");
          mediaBtn.type = "button";
          mediaBtn.className = "media-link link-btn";
          mediaBtn.textContent = text;
          mediaBtn.addEventListener("click", function () {
            openExternalLink(href);
          });
          wrapper.append(audio, mediaBtn);
          list.append(wrapper);
        } else {
          const mediaBtn = document.createElement("button");
          mediaBtn.type = "button";
          mediaBtn.className = "media-link link-btn";
          mediaBtn.textContent = text;
          mediaBtn.addEventListener("click", function () {
            openExternalLink(href);
          });
          list.append(mediaBtn);
        }
      } else {
        const span = document.createElement("span");
        span.className = "muted";
        span.textContent = "Couldn’t download " + (entry && entry.url ? entry.url : "");
        list.append(span);
      }
    });
  } else if (Array.isArray(data.urls)) {
    data.urls.forEach(function (url) {
      count++;
      const mediaBtn = document.createElement("button");
      mediaBtn.type = "button";
      mediaBtn.className = "link-btn";
      mediaBtn.textContent = url;
      mediaBtn.addEventListener("click", function () {
        openExternalLink(url);
      });
      list.append(mediaBtn);
    });
  }
  // Round B (screenshot bug 1): no empty state is rendered here any
  // more. The old .empty div ("No media in this chat yet.") carries
  // 48px margins + 32px padding, which blew the panel up to a 246px
  // empty box. The caller (btn-media) keeps the panel closed when the
  // count is 0 and toasts instead — the panel only ever opens when it
  // has something in it.
  return count;
}

async function loadApprovals() {
  const res = await fetchWithReauth(function () {
    return "/tg-approvals?token=" + enc(sessionToken);
  }, { cache: "no-store" });
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try {
      const j = await res.json();
      msg = errMsg(j, msg);
    } catch (e) {}
    throw new Error(msg);
  }
  const data = await res.json();
  const list = $("approvals-list");
  if (list) list.replaceChildren();
  const empty = $("approvals-empty");
  const needs = !!(data && data.needsApproval);
  const approval = data && data.approval != null ? String(data.approval) : "";
  if (needs && approval) {
    const summary = summarizeApprovalForCard(data);
    const card = document.createElement("div");
    card.className = "approval-card";
    const botEl = document.createElement("div");
    botEl.className = "sub";
    botEl.textContent = BOT_NAMES[bot] || bot || "";
    card.append(botEl);
    // Title = what is being asked. Body = the full Muse text: a
    // 3-line preview, with the rest behind "See details" when long.
    if (summary.title) {
      const titleEl = document.createElement("div");
      titleEl.className = "approval-title";
      titleEl.textContent = summary.title;
      card.append(titleEl);
    }
    const text = document.createElement("div");
    text.className = "approval-text";
    text.textContent = summary.preview;
    card.append(text);
    if (summary.needsExpand) {
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "approval-details-toggle";
      toggle.textContent = "See details";
      toggle.addEventListener("click", function () {
        const expanded = text.textContent === summary.full;
        text.textContent = expanded ? summary.preview : summary.full;
        toggle.textContent = expanded ? "See details" : "Hide details";
      });
      card.append(toggle);
    }
    if (summary.isReviewSummary) {
      // Honest fallback: the probe found nothing behind Review, so
      // the summary is all Muse exposes here. Never invent items.
      const note = document.createElement("div");
      note.className = "approval-details-note";
      note.textContent = "Muse only shows a summary for this one — open the thread to see the full list.";
      card.append(note);
    }
    if (data.threadUrl) {
      // Fold-in round, Bug 3: "Open thread" is a button routed through
      // openExternalLink so the muse.ai thread opens in Telegram's
      // in-app browser, not by navigating the WebView.
      const link = document.createElement("button");
      link.type = "button";
      link.className = "link-btn";
      link.textContent = "Open thread";
      link.addEventListener("click", function () {
        openExternalLink(data.threadUrl);
      });
      card.append(link);
    }
    const btns = document.createElement("div");
    btns.className = "approval-btns";
    const btnApprove = document.createElement("button");
    btnApprove.type = "button";
    btnApprove.className = "btn-approve";
    btnApprove.textContent = "Approve once";
    const btnAlways = document.createElement("button");
    btnAlways.type = "button";
    btnAlways.className = "btn-always";
    btnAlways.textContent = "Always approve";
    if (!summary.alwaysAvailable) {
      // MERGE 2026-12-01: this card offers no Always option in Muse
      // (grouped review: Allow once + Deny only), but the button stays
      // ENABLED on purpose — tapping Always records an always-allow
      // (same bot + same task + same permissions) and approves this one,
      // so repeats auto-approve. Disabling it would regress that fix.
      btnAlways.title = "Muse offers no Always button for this one — tapping Always saves it as always-allow and approves this one; repeats like it auto-approve.";
    }
    const btnDeny = document.createElement("button");
    btnDeny.type = "button";
    btnDeny.className = "btn-deny";
    btnDeny.textContent = "Deny";
    btns.append(btnApprove, btnAlways, btnDeny);
    const result = document.createElement("div");
    result.className = "approval-result";
    card.append(btns, result);
    card.dataset.approvalText = approval;
    card.approvalText = approval;
    btnApprove.addEventListener("click", function () { decideApproval("approve_once", card, result, approval); });
    btnAlways.addEventListener("click", function () { decideApproval("approve_always", card, result, approval); });
    btnDeny.addEventListener("click", function () { decideApproval("deny", card, result, approval); });
    if (list) list.append(card);
    if (empty) empty.hidden = true;
  } else {
    if (empty) empty.hidden = false;
  }
  approvalsCount = (needs && approval) ? 1 : 0;
  const badge = $("approvals-badge");
  if (badge) {
    badge.hidden = approvalsCount === 0;
    badge.textContent = approvalsCount === 1 ? "1" : "";
  }
}

async function decideApproval(decision, card, resultEl, approvalText) {
  // Normalise any wording to a canonical decision first; a Review
  // request is not a decision and never reaches the server as one.
  const canonical = normalizeApprovalDecision(decision);
  const buttons = card ? card.querySelectorAll("button") : [];
  if (!canonical) {
    if (resultEl) {
      resultEl.className = "approval-result bad";
      resultEl.textContent = "Unknown decision — choose Approve once, Always approve, or Deny.";
    }
    haptic("notification", "warning");
    return;
  }
  decision = canonical;
  buttons.forEach(function (b) { b.disabled = true; });
  if (resultEl) {
    resultEl.className = "approval-result";
    resultEl.textContent = "Sending…";
  }
  let res;
  let data = {};
  try {
    if (card && !card.dataset.idemKey) {
      card.dataset.idemKey = (window.crypto && crypto.randomUUID)
        ? crypto.randomUUID() : ("idem-" + Date.now() + "-" + Math.random());
    }
    res = await fetch("/tg-approvals-decide", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: sessionToken, decision: decision, approval_text: approvalText, idempotency_key: card ? card.dataset.idemKey + ":" + decision : undefined }),
      cache: "no-store"
    });
    try { data = await res.json(); } catch (e) { data = {}; }
  } catch (e) {
    if (resultEl) {
      resultEl.className = "approval-result bad";
      resultEl.textContent = "Could not reach Muse — tap again.";
    }
    haptic("notification", "error");
    buttons.forEach(function (b) { b.disabled = false; });
    return;
  }
  const status = approvalResultKind(data && data.status);
  if (status === "ok") {
    if (card) card.classList.add("done");
    buttons.forEach(function (b) { b.disabled = true; });
    if (resultEl) {
      resultEl.className = "approval-result good";
      resultEl.textContent = (data.label != null ? String(data.label) : "Done") + ". You can close this."
        + (data.note != null && String(data.note) ? " " + String(data.note) : "");
    }
    haptic("notification", "success");
    if (Array.isArray(data.followup)) {
      data.followup.forEach(function (item) {
        if (typeof item !== "string") return;
        const div = document.createElement("div");
        div.style.whiteSpace = "pre-wrap";
        div.textContent = item;
        if (card) card.append(div);
      });
    }
    checkApprovalsQuiet();
    return;
  }
  if (status === "expired") {
    if (card) {
      if (card.parentNode) card.parentNode.removeChild(card);
      else card.remove();
    }
    showToast((data && data.message) ? String(data.message) : "No approval waiting — it may have expired.");
    haptic("notification", "warning");
    loadApprovals().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
    return;
  }
  if (status === "changed") {
    if (card) {
      if (card.parentNode) card.parentNode.removeChild(card);
      else card.remove();
    }
    showToast((data && data.message) ? String(data.message) : "Approval changed.");
    haptic("notification", "warning");
    loadApprovals().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
    return;
  }
  if (status === "nobutton") {
    if (resultEl) {
      resultEl.className = "approval-result warn";
      resultEl.textContent = (data && data.message) ? String(data.message) : "This approval is still waiting, but the card has no Approve button.";
    }
    haptic("notification", "warning");
    buttons.forEach(function (b) { b.disabled = false; });
    return;
  }
  if (resultEl) {
    resultEl.className = "approval-result bad";
    resultEl.textContent = (data && (data.message || data.error)) ? String(data.message || data.error) : "Could not reach Muse — tap again.";
  }
  haptic("notification", "error");
  buttons.forEach(function (b) { b.disabled = false; });
}

async function checkApprovalsQuiet() {
  try {
    if (!sessionToken) return;
    const res = await fetchWithReauth(function () {
      return "/tg-approvals?token=" + enc(sessionToken);
    }, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json().catch(function () { return {}; });
    approvalsCount = (data && data.needsApproval) ? 1 : 0;
    const badge = $("approvals-badge");
    if (badge) {
      badge.hidden = approvalsCount === 0;
      badge.textContent = approvalsCount === 1 ? "1" : "";
    }
  } catch (e) {}
}

async function loadSecureRequests() {
  const res = await fetchWithReauth(function () {
    return "/tg-secure-requests?token=" + enc(sessionToken);
  }, { cache: "no-store" });
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try {
      const j = await res.json();
      msg = errMsg(j, msg);
    } catch (e) {}
    throw new Error(msg);
  }
  const data = await res.json();
  secureRequests = Array.isArray(data && data.requests) ? data.requests : [];
  const list = $("secure-list");
  if (list) list.replaceChildren();
  const empty = $("secure-empty");
  const form = $("secure-form");
  if (form) form.hidden = true;
  try { updateTelegramMainButton(); } catch (e) {}
  if (secureRequests.length === 0) {
    if (empty) empty.hidden = false;
    return;
  }
  if (empty) empty.hidden = true;
  secureRequests.forEach(function (req) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "secure-row";
    const botEl = document.createElement("div");
    botEl.textContent = BOT_NAMES[req && req.bot] || (req && req.bot) || "";
    const purposeEl = document.createElement("div");
    purposeEl.textContent = req && req.purpose != null ? String(req.purpose) : "";
    const createdEl = document.createElement("div");
    createdEl.textContent = "Requested " + (req && req.created != null ? String(req.created) : "");
    row.append(botEl, purposeEl, createdEl);
    row.addEventListener("click", function () { openSecureForm(req); });
    if (list) list.append(row);
  });
}

function openSecureForm(req) {
  secureSelected = req;
  const title = $("secure-form-title");
  if (title) title.textContent = (BOT_NAMES[req && req.bot] || (req && req.bot) || "") + " — " + (req && req.purpose != null ? String(req.purpose) : "");
  ["secure-site", "secure-username", "secure-password"].forEach(function (id) {
    const el = $(id);
    if (el) el.value = "";
  });
  const msg = $("secure-msg");
  if (msg) {
    msg.textContent = "";
    msg.className = "hint";
  }
  const form = $("secure-form");
  if (form) form.hidden = false;
  // Round A: the Telegram MainButton becomes the native Submit while
  // this form is open.
  try { updateTelegramMainButton(); } catch (e) {}
}

async function submitSecureForm() {
  if (secureSubmitting) return;
  const siteInput = $("secure-site");
  const userInput = $("secure-username");
  const passInput = $("secure-password");
  const site = siteInput && siteInput.value ? siteInput.value.trim() : "";
  const username = userInput && userInput.value ? userInput.value.trim() : "";
  const password = passInput && passInput.value ? passInput.value : "";
  const msg = $("secure-msg");
  if (!site) {
    if (msg) msg.textContent = "Please enter the site / URL.";
    return;
  }
  if (!username) {
    if (msg) msg.textContent = "Please enter the username.";
    return;
  }
  if (!password) {
    if (msg) msg.textContent = "Please enter the password.";
    return;
  }
  if (msg) {
    msg.textContent = "Sending…";
    msg.className = "hint";
  }
  secureSubmitting = true;
  const btn = $("btn-secure-submit");
  if (btn) btn.disabled = true;
  try {
    const res = await fetch("/tg-secure-submit-app", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        token: sessionToken,
        bot: secureSelected && secureSelected.bot,
        purpose: secureSelected && secureSelected.purpose,
        created: secureSelected && secureSelected.created,
        site: site,
        username: username,
        password: password,
        initData: initDataRaw
      }),
      cache: "no-store"
    });
    let data = {};
    try { data = await res.json(); } catch (e) { data = {}; }
    if (res.ok && data && data.status === "ok") {
      if (msg) {
        msg.textContent = "Saved securely.";
        msg.className = "hint";
      }
      if (siteInput) siteInput.value = "";
      if (userInput) userInput.value = "";
      if (passInput) passInput.value = "";
      const form = $("secure-form");
      if (form) form.hidden = true;
      secureSelected = null;
      haptic("notification", "success");
      try { updateTelegramMainButton(); } catch (e) {}
      showToast("Saved securely.");
      loadSecureRequests().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
    } else {
      if (msg) msg.textContent = (data && (data.message || data.error)) || ("HTTP " + res.status);
      haptic("notification", "error");
    }
  } catch (e) {
    if (msg) msg.textContent = "Network error — tap again.";
    haptic("notification", "error");
  } finally {
    if (btn) btn.disabled = false;
    secureSubmitting = false;
  }
}

function bindEvents() {
  const btnThreads = $("btn-threads");
  if (btnThreads) btnThreads.addEventListener("click", function () {
    showView("threads");
  });

  const btnNew = $("btn-new");
  if (btnNew) btnNew.addEventListener("click", function () {
    haptic("selection");
    pendingNewThread = true;
    openThread(null).catch(function (e) { showToast(e && e.message ? e.message : "Failed to open"); });
  });

  const btnOlder = $("btn-older");
  if (btnOlder) btnOlder.addEventListener("click", function () {
    // Round A: the button shows its busy state while the page loads —
    // the old version stayed tappable and silent during a slow fetch.
    btnOlder.disabled = true;
    const oldText = btnOlder.textContent;
    btnOlder.textContent = "Loading…";
    (async function () {
      try {
        await loadOlderMessages();
      } catch (e) {
        showToast(e && e.message ? e.message : "Failed to load");
      } finally {
        btnOlder.disabled = false;
        btnOlder.textContent = oldText;
      }
    })();
  });

  const btnMedia = $("btn-media");
  if (btnMedia) btnMedia.addEventListener("click", function () {
    const panel = $("media-panel");
    if (!mediaPanelOpen) {
      // Round B (screenshot bug 1): the panel only opens when there IS
      // media. Opening it for an empty chat showed a 246px empty box
      // (the .empty state's margins inside the panel); now an empty
      // chat just toasts and the panel stays closed.
      loadMedia().then(function (count) {
        if (count > 0) {
          mediaPanelOpen = true;
          if (panel) panel.hidden = false;
        } else {
          showToast("No media in this chat yet.");
        }
      }).catch(function (e) { showToast(e && e.message ? e.message : "Failed to load media"); });
    } else {
      mediaPanelOpen = false;
      if (panel) panel.hidden = true;
    }
  });

  const btnMediaClose = $("btn-media-close");
  if (btnMediaClose) btnMediaClose.addEventListener("click", function () {
    mediaPanelOpen = false;
    const panel = $("media-panel");
    if (panel) panel.hidden = true;
  });

  const btnVoice = $("btn-voice");
  if (btnVoice) btnVoice.addEventListener("click", function () { startVoiceRecording(); });

  const btnVoiceStop = $("btn-voice-stop");
  if (btnVoiceStop) btnVoiceStop.addEventListener("click", function () { stopVoiceRecording(); });

  const btnAttach = $("btn-attach");
  if (btnAttach) btnAttach.addEventListener("click", function () {
    const fi = $("file-input");
    if (fi) fi.click();
  });

  const fileInput = $("file-input");
  if (fileInput) fileInput.addEventListener("change", async function () {
    const file = fileInput.files && fileInput.files[0];
    if (!file) return;
    if (file.size > 26 * 1024 * 1024) {
      showToast("File too large (26 MB max)");
      fileInput.value = "";
      return;
    }
    const fd = new FormData();
    fd.append("file", file);
    fd.append("token", sessionToken);
    try {
      const res = await fetch("/tg-upload", { method: "POST", body: fd, cache: "no-store" });
      const data = await res.json().catch(function () { return {}; });
      if (!res.ok) {
        showToast(data.message || data.error || res.statusText || "Upload failed");
        // Round B: without this the input keeps the failed file selected,
        // so picking the same file again fires no change event and the
        // upload can never be retried.
        fileInput.value = "";
        return;
      }
      attachedFileName = data.name || file.name;
      attachedFileBytes = data.bytes != null ? data.bytes : file.size;
      fileInput.value = "";
      updateAttachChip();
    } catch (e) {
      showToast(e && e.message ? e.message : "Upload failed");
      fileInput.value = "";
    }
  });

  const btnSend = $("btn-send");
  if (btnSend) btnSend.addEventListener("click", function () { handleSend(); });

  const promptInput = $("prompt-input");
  if (promptInput) {
    promptInput.addEventListener("input", function () { autoGrow(promptInput); });
    promptInput.addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        handleSend();
      }
    });
  }

  const btnMoreThreads = $("btn-more-threads");
  if (btnMoreThreads) btnMoreThreads.addEventListener("click", async function () {
    btnMoreThreads.disabled = true;
    const oldText = btnMoreThreads.textContent;
    btnMoreThreads.textContent = "Loading…";
    try {
      await fetchThreadsPage(threadsOffset, true);
    } catch (e) {
      showToast(e && e.message ? e.message : "Failed to load");
    } finally {
      btnMoreThreads.disabled = false;
      btnMoreThreads.textContent = oldText;
    }
  });

  const btnRetry = $("btn-retry");
  if (btnRetry) btnRetry.addEventListener("click", function () {
    const es = $("error-screen");
    const errorVisible = !!es && !es.hidden;
    if (errorVisible) {
      location.reload();
    } else {
      // Round B: with no live stream there is nothing to reconnect to —
      // the old code left the pill on "Reconnecting…" forever.
      if (!activeStreamId) { setStatus(null); return; }
      reconnectAttempts = 0;
      setStatus("Reconnecting…");
      consumeStream();
    }
  });

  const btnApprovals = $("btn-approvals");
  if (btnApprovals) btnApprovals.addEventListener("click", function () {
    showView("approvals");
    loadApprovals().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
  });

  const btnSecure = $("btn-secure");
  if (btnSecure) btnSecure.addEventListener("click", function () {
    showView("secure");
    loadSecureRequests().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
  });

  const btnApprovalsRefresh = $("btn-approvals-refresh");
  if (btnApprovalsRefresh) btnApprovalsRefresh.addEventListener("click", function () {
    loadApprovals().catch(function (e) { showToast(e && e.message ? e.message : "Failed to load"); });
  });

  const btnSecureSubmit = $("btn-secure-submit");
  if (btnSecureSubmit) btnSecureSubmit.addEventListener("click", function () { submitSecureForm(); });

  const btnSecureCancel = $("btn-secure-cancel");
  if (btnSecureCancel) btnSecureCancel.addEventListener("click", function () {
    const form = $("secure-form");
    if (form) form.hidden = true;
    secureSelected = null;
    try { updateTelegramMainButton(); } catch (e) {}
  });

  // Round A: search inside the open chat (client-side, loaded messages
  // only) + Escape as a back key on desktop.
  if (!chatSearchWired) {
    const search = $("chat-search");
    if (search) {
      search.addEventListener("input", function () { filterChatMessages(search.value); });
      search.addEventListener("keydown", function (e) {
        if (e && e.key === "Escape") {
          search.value = "";
          filterChatMessages("");
          try { search.blur(); } catch (err) {}
          // Stop here: without this the document-level Escape handler
          // below would ALSO fire and navigate out of the chat.
          try { e.stopPropagation(); } catch (err) {}
        }
      });
      chatSearchWired = true;
    }
  }
  document.addEventListener("keydown", function (e) {
    if (e && e.key === "Escape" && !e.defaultPrevented) {
      // Escape in a text field just leaves the field — it never
      // navigates away from the chat the user is typing in.
      const ae = (typeof document !== "undefined") ? document.activeElement : null;
      if (ae && (ae.id === "prompt-input" || ae.id === "chat-search" || ae.id === "thread-search")) {
        try { ae.blur(); } catch (err) {}
        return;
      }
      if (isContextMenuOpen() || mediaPanelOpen || currentViewName() !== "threads") {
        try { e.preventDefault(); } catch (err) {}
        goBack();
      }
    }
  });

  function reportVisibility() {
    if (!sessionToken) return;
    try {
      fetch("/tg-visibility", { method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: sessionToken, visible: !document.hidden }),
        cache: "no-store", keepalive: true }).catch(function () {});
    } catch (e) {}
  }
  document.addEventListener("visibilitychange", function () {
    reportVisibility();
    if (!document.hidden) refreshCurrentThread().catch(function () {});
  });
  setInterval(function () { if (!document.hidden) reportVisibility(); }, 10000);
  reportVisibility();
  window.addEventListener("pageshow", function (e) {
    if (e && e.persisted) refreshCurrentThread().catch(function () {});
  });
}

// Round B (New chat, urgent 2): boot-time recovery for a new-thread
// turn that finished while the app was closed. The pending-adoption
// record names the stream; the status endpoint resolves it to the
// thread URL (within the 15-min stream retention). If the stream record
// is already swept, fall back to finding the thread by its
// prompt-derived title in the fresh list (Muse titles a new thread from
// its first message). If the turn is still running (done:false), return
// null — tryReattachStream will rejoin it; guessing a thread by title
// now would only be undone by the rejoin. Returns {target, title} or
// null. Never throws.
async function recoverPendingAdoption(chats) {
  try {
    const rec = pendingAdoptionRead();
    if (!rec) return null;
    const promptTitle = (typeof rec.prompt === "string" && rec.prompt.trim() !== "")
      ? rec.prompt.trim().slice(0, 60) : null;
    if (rec.stream_id && sessionToken) {
      try {
        const res = await fetchWithReauth(function () {
          return "/tg-stream-status?token=" + enc(sessionToken) + "&stream_id=" + enc(rec.stream_id);
        }, { cache: "no-store" });
        if (res.ok) {
          const data = await res.json().catch(function () { return {}; });
          // Round B (New chat): the thread URL can appear on the status
          // record as soon as the thread is created — BEFORE the turn
          // finishes. Returning it now (and clearing the record) opens
          // the thread while the reply is still streaming, and the
          // rejoin then wipes the view back to a new chat with the
          // adoption record already gone (user bubble retired as stale,
          // title stuck on "New chat"). Only recover a FINISHED turn
          // here; a running turn returns null so tryReattachStream
          // rejoins it with the record intact.
          if (data && data.done === false) return null;
          if (data && typeof data.new_thread_url === "string" && data.new_thread_url !== "") {
            try { pendingAdoptionClear("recover-url"); } catch (e) {}
            return { target: data.new_thread_url, title: promptTitle || data.new_thread_url };
          }
        }
      } catch (e) {}
    }
    if (promptTitle && Array.isArray(chats)) {
      // Title fallback is a guess: only an EXACT, UNIQUE title match is
      // safe. Prefix matching adopted the wrong chat when two prompts
      // shared an opening (or a short title prefixed the prompt).
      const prompt = rec.prompt.trim().toLowerCase();
      let match = null;
      let matches = 0;
      for (let i = 0; i < chats.length; i++) {
        const title = threadTitleOf(chats[i]);
        if (!title) continue;
        if (title.toLowerCase() === prompt) {
          matches += 1;
          match = { target: threadTargetOf(chats[i]), title: title };
        }
      }
      if (matches === 1) return match;
    }
    return null;
  } catch (e) { return null; }
}

// r7: instant paint from the durable cache — runs synchronously at the
// start of init(), before any fetch or CloudStorage round-trip. Paints
// the persisted thread list (if any) and, when the last-read thread has
// persisted messages, the messages themselves, via the same renderers
// the live paths use (renderThreadRows / renderCachedMessages), so the
// rows and bubbles are identical to a fresh load. Returns the painted
// thread target, or null when nothing was cached. The paint is
// provisional: init()'s background refresh reconciles it against fresh
// server data (replace mode) and validates it against the fresh list.
// Cached messages are server-echoed history only (cacheThread is fed
// solely by /tg-chat responses) — a failed send lives in the outbox and
// renders from there as Failed + Retry via renderPendingForCurrentThread,
// never as a sent message.
function paintCachedBoot() {
  pinToBottom = true;
  scrollGen++;
  try {
    if (Array.isArray(cachedThreadsList) && cachedThreadsList.length > 0) {
      firstPageChats = cachedThreadsList;
      firstThreadTitle = threadTitleOf(cachedThreadsList[0]);
      firstThreadTarget = threadTargetOf(cachedThreadsList[0]);
      threadsOffset = cachedThreadsList.length;
      const list = $("thread-list");
      if (list) list.replaceChildren();
      renderThreadRows(cachedThreadsList);
      try { markOpenThread(); } catch (e) {}
      const more = $("btn-more-threads");
      if (more) more.hidden = !(threadsOffset < cachedThreadsTotal);
      const empty = $("threads-empty");
      if (empty) empty.hidden = true;
      const loading = $("threads-loading");
      if (loading) loading.hidden = true;
    }
  } catch (e) {}
  let saved = null;
  try { saved = readLastThreadSync(); } catch (e) { saved = null; }
  if (saved && saved.target) {
    const entry = getCachedThread(saved.target);
    if (entry && Array.isArray(entry.messages) && entry.messages.length > 0) {
      currentThreadTitle = (typeof saved.title === "string" && saved.title !== "") ? saved.title : saved.target;
      const painted = renderCachedMessages(saved.target);
      if (painted > 0) {
        scrollToBottomPending = true;
        showView("chat");
        try { markOpenThread(); } catch (e) {}
        return saved.target;
      }
    }
  }
  return null;
}

// r7: telegram-web-app.js loads async now (index.html), so window.Telegram
// may not exist yet when this deferred script runs. Poll briefly for it
// (initData present) instead of failing instantly; resolves immediately
// when Telegram is already there (tests, fast loads). False after the
// timeout means "not in Telegram" — init() then shows the error screen.
function waitForTelegram(timeoutMs) {
  const deadline = Date.now() + (typeof timeoutMs === "number" ? timeoutMs : 3000);
  return new Promise(function (resolve) {
    function check() {
      try {
        const tg = window.Telegram && window.Telegram.WebApp;
        if (tg && typeof tg.initData === "string" && tg.initData !== "") return resolve(true);
      } catch (e) {}
      if (Date.now() >= deadline) return resolve(false);
      setTimeout(check, 50);
    }
    check();
  });
}

async function init() {
  if (!document) return;
  bindEvents();
  updateVoiceButton();
  const params = new URLSearchParams(location.search);
  bot = params.get("bot");
  // r7: instant paint from the durable cache, synchronously, before any
  // fetch — threads list + last thread's messages. No network, no
  // CloudStorage round-trip (localStorage mirror only). The background
  // refresh below reconciles it against fresh data.
  let bootTarget = null;
  try { bootTarget = paintCachedBoot(); } catch (e) { bootTarget = null; }
  // Bot display names are cosmetic; never delay first paint or auth.
  loadBotNames().then(function () {
    try {
      const el = $("bot-name");
      if (el && bot) el.textContent = BOT_NAMES[bot] || bot;
    } catch (e) {}
  }).catch(function () {});
  // r7: telegram-web-app.js now loads async — wait for it briefly instead
  // of failing instantly when it has not arrived yet.
  let tg = window.Telegram && window.Telegram.WebApp;
  if (!tg || !tg.initData) {
    const arrived = await waitForTelegram(3000);
    tg = window.Telegram && window.Telegram.WebApp;
    if (!arrived || !tg || !tg.initData) {
      showError("Open this chat from Telegram", "Use the Chat button in your bot DM...");
      return;
    }
  }
  // Round A: native Telegram chrome (expand, no swipe-down-close,
  // header/background colours, platform + theme stamps, BackButton /
  // MainButton) + keyboard avoidance. setupTelegramChrome also calls
  // tg.ready() — the plain ready()/expand() pair it replaces.
  setupTelegramChrome();
  setupKeyboardAvoidance();
  applyKeyboardInset();
  initDataRaw = (tg && tg.initData) ? tg.initData : "";
  const nameEl = $("bot-name");
  if (nameEl) nameEl.textContent = (bot && BOT_NAMES[bot]) || bot || "";
  try {
    await authenticate();
  } catch (e) {
    showError("Couldn’t verify Telegram login", e && e.message ? e.message : String(e));
    return;
  }
  // r7: batch the two CloudStorage reads on the critical path (last
  // thread + saved stream record) in parallel; the stream record is
  // reused by tryReattachStream instead of a second round-trip.
  let saved = null;
  try { saved = await readLastThreadAndStream(); } catch (e) { saved = null; }
  // The cloud record is authoritative over the local mirror the boot
  // paint used; when there is no cloud record, the mirror still stands.
  if (!saved) {
    try { saved = readLastThreadSync(); } catch (e) { saved = null; }
  }
  const target = deepLinkTarget(location.search, tg.initDataUnsafe && tg.initDataUnsafe.start_param);
  const restoreTarget = (typeof target === "string" && target !== "") ? target
    : (saved && saved.target ? saved.target : bootTarget);
  const restoreTitle = (typeof target === "string" && target !== "") ? null
    : (saved && typeof saved.title === "string" && saved.title !== "" ? saved.title : null);
  lastReplaceRefreshOk = null;
  // r7: the restore target is known before the list loads, so the list
  // and the thread history fetch IN PARALLEL instead of sequentially.
  // The open is validated against the fresh list once both land (below).
  const listP = loadThreads()
    .then(function () { return { ok: true }; })
    .catch(function (e) { return { ok: false, error: e }; });
  let openP;
  if (restoreTarget) {
    openP = openThread(restoreTarget, restoreTitle)
      .then(function () { return { ok: true }; })
      .catch(function (e) { return { ok: false, error: e }; });
  } else {
    openP = Promise.resolve({ ok: false, error: null });
  }
  const settled = await Promise.all([listP, openP]);
  const listOk = settled[0].ok;
  let openedOk = settled[1].ok && currentChat != null && String(currentChat) !== "";
  let failedTarget = settled[1].ok ? null : restoreTarget;
  try {
    if (listOk) {
      // Round B (New chat, urgent 2): recover a new-thread turn that
      // finished while the app was closed BEFORE the restore pick —
      // otherwise the pick falls back to the old/active thread and the
      // new chat is lost. An explicit deep link still wins over recovery.
      let recovered = null;
      if (!target) {
        try { recovered = await recoverPendingAdoption(firstPageChats); } catch (e) { recovered = null; }
      }
      if (recovered && recovered.target && String(recovered.target) !== String(currentChat)) {
        try {
          await openThread(recovered.target, recovered.title);
          openedOk = currentChat != null && String(currentChat) !== "";
          if (!openedOk) failedTarget = recovered.target;
        } catch (e) {
          openedOk = false;
          failedTarget = recovered.target;
        }
      }
      // r7: validate the (possibly cached) paint against the fresh list.
      // Only a cached paint can be stale here — a live open already
      // proved the thread exists by fetching it. A cached thread is
      // dropped only when BOTH the fresh first page lacks it AND its
      // background replace refresh failed (a successful refresh proves
      // the server still serves it — e.g. a page-2 thread the first page
      // never lists). A dropped paint clears its durable copy and falls
      // back to the validated restore pick below.
      if (openedOk && bootTarget && String(currentChat) === String(bootTarget) && lastReplaceRefreshOk === false) {
        const inList = firstPageChats.some(function (c) {
          return !!c && (threadTargetOf(c) === currentChat ||
            sameThreadTitle(threadTitleOf(c), currentThreadTitle || ""));
        });
        if (!inList && !isServerThreadUrl(currentChat)) {
          failedTarget = currentChat;
          try { removePersistedThread(currentChat); } catch (e) {}
          openedOk = false;
          currentChat = null;
        }
      }
    }
    if (!openedOk) {
      if (listOk) {
        // M1: the restore target comes ONLY from pickRestoreTarget, which
        // validates saved/deep-link targets against the fresh list. The
        // old fallback (resolveRestoreTarget) restored a saved target or
        // chats[0] unvalidated whenever pick returned null — e.g. an empty
        // list — which is how a stale target became currentChat.
        // r6 shape, preserved: this pick is the FIRST attempt when no
        // parallel open ran (failedTarget null) — it may legitimately be
        // the home/active thread when that is the only thread. It is the
        // RETRY when a parallel open already failed (failedTarget set) —
        // then the failed target is excluded and home is never the
        // default fallback. A first pick that fails gets the same retry
        // treatment in the catch below.
        const picked = pickRestoreTarget(target, saved, firstPageChats, failedTarget);
        const retry = picked ? picked.target : null;
        const retryTitle = picked ? picked.title : null;
        const isRetry = failedTarget != null && failedTarget !== "";
        const retryIsHome = !!picked && (isHomeThreadTitle(retryTitle) ||
          (retry === firstThreadTarget && isHomeThreadTitle(firstThreadTitle)));
        if (retry && retry !== failedTarget && (!isRetry || !retryIsHome)) {
          try {
            await openThread(retry, retryTitle);
            openedOk = currentChat != null && String(currentChat) !== "";
          } catch (e2) {
            if (!isRetry) {
              // Bug-1 fallback: re-run the restore priority without the
              // failed target instead of jumping to chats[0]
              // (firstThreadTarget), which may be the "Main chat" home
              // thread. Never open home as default.
              const retry2 = pickRestoreTarget(target, saved, firstPageChats, retry);
              const retry2IsHome = !!retry2 && (isHomeThreadTitle(retry2.title) ||
                (retry2.target === firstThreadTarget && isHomeThreadTitle(firstThreadTitle)));
              if (retry2 && retry2.target && retry2.target !== retry && !retry2IsHome) {
                try {
                  await openThread(retry2.target, retry2.title);
                  openedOk = currentChat != null && String(currentChat) !== "";
                } catch (e3) {
                  showToast(e3 && e3.message ? e3.message : "Failed to load");
                }
              } else {
                showToast(e2 && e2.message ? e2.message : "Failed to load");
              }
            } else {
              showToast(e2 && e2.message ? e2.message : "Failed to load");
            }
          }
        } else if (!currentChat) {
          showView("threads");
          const title = $("thread-title");
          if (title) title.textContent = "No chats yet";
        } else {
          showToast((settled[1].error && settled[1].error.message) ? settled[1].error.message : "Failed to load");
        }
      } else if (bootTarget && currentChat) {
        // List failed but the cached thread is on screen — keep it, don't
        // blank the screen with an error. (r6 showed an error here
        // because the open never ran; r7 already painted + opened.)
        if (lastReplaceRefreshOk === false) showToast("Couldn't refresh chats — showing saved copy");
      } else {
        showError("Couldn't load chats", (settled[0].error && settled[0].error.message) ? settled[0].error.message : "Failed to load chats");
      }
    }
  } catch (e) {
    if (!openedOk && !currentChat) {
      showError("Couldn't load chats", (e && e.message) ? e.message : "Failed to load chats");
    }
  }
  // r7: stream re-attach + approvals run CONCURRENTLY, not sequentially
  // after history paints — and neither blocks first paint (messages were
  // already painted from cache, or by the parallel open above). Media
  // still loads only on tap (loadMedia), never on boot.
  await Promise.allSettled([
    (async function () { try { await tryReattachStream(); } catch (e) {} })(),
    (async function () { try { await checkApprovalsQuiet(); } catch (e) {} })()
  ]);
  // Fold-in round, Bug 2: warm neighbour threads after init so the next chat switch is instant.
  try { prefetchNeighbours(saved && saved.target ? saved.target : null); } catch (e) {}
}

if (typeof document !== "undefined") {
  document.addEventListener("DOMContentLoaded", init);
}

const miniAppExports = {
  extractSseEvents: extractSseEvents,
  streamUrl: streamUrl,
  deepLinkTarget: deepLinkTarget,
  escapeHtmlText: escapeHtmlText,
  stripRelativeTimeSuffix: stripRelativeTimeSuffix,
  sameThreadTitle: sameThreadTitle,
  threadTitleOf: threadTitleOf,
  mediaBasename: mediaBasename,
  approvalResultKind: approvalResultKind,
  normalizeApprovalDecision: normalizeApprovalDecision,
  summarizeApprovalForCard: summarizeApprovalForCard,
  isAudioUrl: isAudioUrl,
  voiceNotePrompt: voiceNotePrompt,
  truncateForSpeech: truncateForSpeech,
  lastThreadKey: lastThreadKey,
  streamKey: streamKey,
  threadTargetOf: threadTargetOf,
  resolveRestoreTarget: resolveRestoreTarget,
  pickRestoreTarget: pickRestoreTarget,
  isHomeThreadTitle: isHomeThreadTitle,
  deriveMessageStatuses: deriveMessageStatuses,
  historyPageDone: historyPageDone,
  streamThreadMatches: streamThreadMatches,
  routeExternalUrl: routeExternalUrl,
  openExternalLink: openExternalLink,
  openThread: openThread,
  handleSend: handleSend,
  // Round B (New chat, urgent 2): adoption + restore helpers for tests.
  isServerThreadUrl: isServerThreadUrl,
  pendingAdoptionRead: pendingAdoptionRead,
  pendingAdoptionWrite: pendingAdoptionWrite,
  pendingAdoptionClear: pendingAdoptionClear,
  pendingAdoptionNoteStream: pendingAdoptionNoteStream,
  resolvePendingAdoption: resolvePendingAdoption,
  adoptFromPending: adoptFromPending,
  recoverPendingAdoption: recoverPendingAdoption,
  streamWasNewThread: streamWasNewThread,
  // CHANGED: expose init / SSE finalize / adoption for the app.js fix tests.
  init: init,
  handleSseEvent: handleSseEvent,
  finalizeTurn: finalizeTurn,
  adoptCurrentThreadIdentity: adoptCurrentThreadIdentity,
  // CHANGED: expose the Bug-2 client-cache helpers for tests.
  mergeMessagesByKey: mergeMessagesByKey,
  cacheThread: cacheThread,
  getCachedThread: getCachedThread,
  isCacheComplete: isCacheComplete,
  renderCachedMessages: renderCachedMessages,
  refreshThreadDelta: refreshThreadDelta,
  fetchThreadIntoCache: fetchThreadIntoCache,
  prefetchNeighbours: prefetchNeighbours,
  filterThreads: filterThreads,
  copyMessageText: copyMessageText,
  renderMessage: renderMessage,
  createStreamingBubble: createStreamingBubble,
  showTypingBubble: showTypingBubble,
  hideTypingBubble: hideTypingBubble,
  isTypingBubbleVisible: isTypingBubbleVisible,
  openMessageMenu: openMessageMenu,
  closeContextMenu: closeContextMenu,
  isContextMenuOpen: isContextMenuOpen,
  startReply: startReply,
  getReaction: getReaction,
  setReaction: setReaction,
  reactionKeyFor: reactionKeyFor,
  messageTextOf: messageTextOf,
  botDisplayName: botDisplayName,
  LONG_PRESS_MS: LONG_PRESS_MS,
  REACTION_EMOJIS: REACTION_EMOJIS,
  fetchThreadsPage: fetchThreadsPage,
  loadThreads: loadThreads,
  streamRenderAllowed: streamRenderAllowed,
  // Round 3: open indicator + thread preview helpers, exposed for tests.
  markOpenThread: markOpenThread,
  threadPreviewOf: threadPreviewOf,
  formatThreadTime: formatThreadTime,
  showThreadsError: showThreadsError,
  clearThreadsError: clearThreadsError,
  errMsg: errMsg,
  // Fix round, Bugs 1 + 4: scroll helpers, history loaders, and the
  // durable outbox, exposed for tests.
  scrollToBottom: scrollToBottom,
  scrollToBottomSettled: scrollToBottomSettled,
  isNearBottom: isNearBottom,
  // Round 2: pin state + build stamp + on-demand older loader, exposed
  // for tests (see the "expose ... for tests" precedent above).
  isPinnedToBottom: function () { return pinToBottom; },
  loadChat: loadChat,
  loadOlderMessages: loadOlderMessages,
  // Round A: platform layer, haptics, keyboard, BackButton/MainButton,
  // date separators, chat states, in-chat search — exposed for tests.
  telegramPlatform: telegramPlatform,
  isIOS: isIOS,
  isAndroid: isAndroid,
  haptic: haptic,
  keyboardHeightFrom: keyboardHeightFrom,
  applyKeyboardInset: applyKeyboardInset,
  setupKeyboardAvoidance: setupKeyboardAvoidance,
  setupTelegramChrome: setupTelegramChrome,
  updateTelegramBackButton: updateTelegramBackButton,
  updateTelegramMainButton: updateTelegramMainButton,
  goBack: goBack,
  currentViewName: currentViewName,
  dateSeparatorLabel: dateSeparatorLabel,
  renderDateSeparators: renderDateSeparators,
  showChatLoading: showChatLoading,
  clearChatOverlays: clearChatOverlays,
  showChatInlineError: showChatInlineError,
  maybeShowChatEmpty: maybeShowChatEmpty,
  chatMessageMatches: chatMessageMatches,
  filterChatMessages: filterChatMessages,
  // r7: durable-cache + parallel-init helpers, exposed for tests.
  renderThreadRows: renderThreadRows,
  paintCachedBoot: paintCachedBoot,
  waitForTelegram: waitForTelegram,
  readLastThreadAndStream: readLastThreadAndStream,
  readLastThreadSync: readLastThreadSync,
  refreshThreadReplace: refreshThreadReplace,
  cacheThreadReplace: cacheThreadReplace,
  mergeMonotonicMessages: mergeMonotonicMessages,
  domMessagesSnapshot: domMessagesSnapshot,
  loadPersistedCache: loadPersistedCache,
  persistThreadEntry: persistThreadEntry,
  persistThreadsList: persistThreadsList,
  removePersistedThread: removePersistedThread,
  // Round B: re-auth helper, DOM dedup, stream reconnect — exposed for
  // tests.
  fetchWithReauth: fetchWithReauth,
  dedupeAgainstDom: dedupeAgainstDom,
  scheduleStreamReconnect: scheduleStreamReconnect,
  MINIAPP_BUILD: MINIAPP_BUILD,
  isImageUrl: isImageUrl,
  attachmentProxyUrl: attachmentProxyUrl,
  friendlyMediaLabel: friendlyMediaLabel,
  readPendingSync: readPendingSync,
  writePendingSync: writePendingSync,
  pendingForThread: pendingForThread,
  renderPendingForCurrentThread: renderPendingForCurrentThread,
  renderPendingBubble: renderPendingBubble,
  retryPendingSend: retryPendingSend,
  failPendingSend: failPendingSend
};

// Test-only mutator: never publish a session-token setter into the
// live Telegram WebView (any injected script could hijack the session).
// Node/vm test harnesses opt in via window.__MINIAPP_TEST__ or module.
if ((typeof window !== "undefined" && window.__MINIAPP_TEST__) ||
    (typeof module !== "undefined" && module.exports)) {
  miniAppExports.__setSessionToken = function (t) { sessionToken = t; };
  miniAppExports.__setStreamBinding = function (chat, buffered) { activeStreamChat = chat; streamBufferedText = buffered || ""; };
  miniAppExports.__getStreamBuffered = function () { return streamBufferedText; };
  miniAppExports.__setCurrentChat = function (c, t) { currentChat = c; currentThreadTitle = t || null; };
}
miniAppExports.trimPending = trimPending;
miniAppExports.pendingEchoed = pendingEchoed;

if (typeof window !== "undefined") {
  window.MiniApp = miniAppExports;
}

// Round 2: visible build stamp — written from MINIAPP_BUILD at load so
// the phone shows which bundle is actually running. index.html carries
// the same string statically, so a mismatch between the stamp and the
// deployed version proves the WebView is running stale code.
try {
  if (typeof console !== "undefined" && console.info) console.info("[miniapp] build " + MINIAPP_BUILD);
} catch (e) {}
try {
  if (typeof document !== "undefined" && document.getElementById) {
    const stamp = document.getElementById("build-stamp");
    if (stamp) stamp.textContent = "build " + MINIAPP_BUILD;
  }
} catch (e) {}

if (typeof module !== "undefined" && module.exports) {
  module.exports = (typeof window !== "undefined" && window.MiniApp) ? window.MiniApp : miniAppExports;
}
