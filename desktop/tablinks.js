// Tab links (optional, off unless the settings file turns them on): the app keeps one WebSocket to a service
// of yours, tells it which tabs are open in which order, and brings a tab to the front of its window when
// the service asks. So a link somewhere else (a chat, a note) can lead to a pawtrace tab. The window itself
// is never raised or focused here; that's for whoever follows the link. Plain Node, so it's testable.
//
// Settings (<config>/pawtrace/desktop.json); no "tabLinks" key = off:
//   "tabLinks": {
//     "url": "wss://links.example/ws",     ws:// only for this machine's loopback: tab titles go over it
//     "app": "pawtrace",                   sent as ?app=…&client=… on connect (this is the default)
//     "linkKey": "Ctrl+Shift+Y"            asks the service to link the tab in front (left out: no key)
//   }
// Messages are JSON text, documented in README.md § Tab links.
//
// A tab's id is its page's path, so it's the same in every window and after a restart. A digitize session's
// path isn't (sessions end with the server), so those go by the file they write (`key` from
// /api/digitize/sessions): the same trace opened again has the same id.
"use strict";

const { createHash, randomUUID } = require("node:crypto");

const MAX_ID = 200;
const QUIET_MS = 90000; // nothing heard for this long: the connection is dead (a laptop that slept), start over
const REPLY_MS = 5000;

function linkSettings(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  let url;
  try {
    url = new URL(raw.url);
  } catch {
    return null;
  }
  const loopback = /^(127(\.\d{1,3}){3}|localhost|\[::1\])$/.test(url.hostname);
  if (url.protocol !== "wss:" && !(url.protocol === "ws:" && loopback)) return null;
  url.hash = "";
  return { url, app: typeof raw.app === "string" && raw.app ? raw.app : "pawtrace", key: parseKey(raw.linkKey) };
}

/** "Ctrl+Shift+Y" → what Electron's before-input-event says for it; null when it isn't a key with Ctrl or Cmd. */
function parseKey(text) {
  if (typeof text !== "string") return null;
  const parts = text.toLowerCase().split("+").map((p) => p.trim());
  const key = parts.pop();
  const has = (...names) => names.some((n) => parts.includes(n));
  const out = { key, control: has("ctrl", "control"), meta: has("cmd", "meta"), shift: has("shift"), alt: has("alt") };
  return key && (out.control || out.meta) ? out : null;
}
const isKey = (want, input) =>
  !!want && input.type === "keyDown" && !input.isAutoRepeat && input.key.toLowerCase() === want.key && ["control", "meta", "shift", "alt"].every((m) => !!input[m] === want[m]);

function tabId({ path, key }) {
  if (key) return `trace:${key}`;
  return path.length <= MAX_ID ? path : `page:${createHash("sha256").update(path).digest("hex").slice(0, 32)}`;
}

/** The page's report, checked: [{path, title, key?}]. */
function tabList(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((t) => t && typeof t.path === "string" && t.path)
    .slice(0, 500)
    .map((t) => ({ path: t.path, title: String(t.title || "").slice(0, 300), key: typeof t.key === "string" && /^[\w-]{1,64}$/.test(t.key) ? t.key : undefined }));
}

/**
 * Starts the connection, or returns null when the settings don't ask for one.
 * `select(path)` brings the page's tab to the front of the window that has it, `isOpen(path)` asks the windows
 * whether one still has it; both resolve to a boolean.
 */
function startTabLinks(raw, { select, isOpen, WebSocket = globalThis.WebSocket, retryMs = 1000, quietMs = QUIET_MS }) {
  const settings = linkSettings(raw);
  if (!settings) {
    if (raw) console.error("pawtrace: tabLinks needs a wss:// url (ws:// for this machine's loopback); it's off");
    return null;
  }
  const { url } = settings;
  url.searchParams.set("app", settings.app);
  url.searchParams.set("client", randomUUID().slice(0, 8));

  const windows = new Map(); // window → its tabs, as its page last said
  const waiting = new Map(); // req → the toggle that waits for its answer
  let ws = null;
  let stopped = false;
  let wait = retryMs;
  let retry = null;
  let quiet = null;
  let sent = null; // the last list this connection got
  let seq = 0;
  let unsent = []; // ids closed while the service was away

  const all = () => [...windows.values()].flat();
  const wire = (t) => ({ id: tabId(t), title: t.title, url: t.path.length <= 2000 ? t.path : "" });
  const send = (msg) => {
    if (!ws || ws.readyState !== 1) return false;
    ws.send(JSON.stringify(msg));
    return true;
  };
  const report = () => {
    const tabs = [...new Map(all().map((t) => [tabId(t), wire(t)])).values()];
    const text = JSON.stringify(tabs);
    if (text !== sent && send({ t: "tabs", tabs })) sent = text;
  };

  const tellClosed = (ids) => {
    if (ids.length && !send({ t: "closed", ids })) unsent = [...unsent, ...ids].slice(-500);
  };

  async function activate(from, msg) {
    const id = String((msg.tab && msg.tab.id) || "");
    let hit = null;
    // Two sessions on one file share an id: the newer one first.
    for (const t of all().filter((t) => tabId(t) === id).reverse()) {
      if (await select(t.path).catch(() => false)) {
        hit = t;
        break;
      }
    }
    if (from === ws) send({ t: "result", req: msg.req, found: !!hit, tab: hit ? wire(hit) : null });
  }

  function hear(from, data) {
    clearTimeout(quiet);
    quiet = setTimeout(() => lost(from), quietMs);
    let msg;
    try {
      msg = JSON.parse(data);
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") return;
    if (msg.t === "ping") send({ t: "pong" });
    else if (msg.t === "activate") void activate(from, msg);
    else if (waiting.has(msg.req)) waiting.get(msg.req)(msg);
  }

  function lost(from) {
    if (from !== ws) return;
    ws = null;
    clearTimeout(quiet);
    for (const answer of [...waiting.values()]) answer(null);
    try {
      from.close();
    } catch {
      /* never opened */
    }
    if (stopped) return;
    retry = setTimeout(connect, wait);
    wait = Math.min(wait * 2, 30000);
  }

  function connect() {
    const mine = new WebSocket(url.href);
    ws = mine;
    sent = null;
    quiet = setTimeout(() => lost(mine), quietMs); // a connection that never opens
    mine.onopen = () => {
      if (mine !== ws) return;
      wait = retryMs;
      report();
      const open = new Set(all().map(tabId));
      tellClosed(unsent.splice(0).filter((id) => !open.has(id)));
    };
    mine.onmessage = (event) => mine === ws && hear(mine, event.data);
    mine.onclose = mine.onerror = () => lost(mine);
  }
  connect();

  return {
    /** A window's tabs now, and the ones closed in it since its last report. */
    async tabs(window, now, closed) {
      windows.set(window, tabList(now));
      report();
      const gone = tabList(closed);
      if (!gone.length) return;
      // Moved to another window isn't closed. A tab is in its new window before it leaves the old one, so asking settles it.
      const still = await Promise.all(gone.map((t) => isOpen(t.path)));
      const open = new Set(all().map(tabId));
      const ids = gone.filter((t, i) => !still[i] && !open.has(tabId(t))).map(tabId);
      tellClosed(ids);
    },
    /** The window closed; that never drops links. */
    drop(window) {
      if (windows.delete(window)) report();
    },
    isLinkKey: (input) => isKey(settings.key, input),
    /** Asks the service to link the page's tab (or unlink it); resolves to what to tell the person. */
    async toggle(path) {
      const tab = path && all().find((t) => t.path === path);
      if (!tab) return "Nothing to link in this tab";
      const req = ++seq;
      const reply = await new Promise((resolve) => {
        const timer = setTimeout(() => resolve(null), REPLY_MS);
        waiting.set(req, (msg) => (clearTimeout(timer), resolve(msg)));
        if (!send({ t: "toggle", target: wire(tab), req })) waiting.get(req)(null);
      });
      waiting.delete(req);
      if (!reply) return "The links service isn't answering";
      if (reply.t !== "toggled") return `Not linked: ${reply.msg || "the links service refused"}`;
      return reply.linked ? `Linked to “${(reply.chat && reply.chat.title) || "chat"}”` : "Unlinked";
    },
    stop() {
      stopped = true;
      clearTimeout(retry);
      if (ws) lost(ws);
    },
  };
}

module.exports = { linkSettings, parseKey, isKey, tabId, startTabLinks };
