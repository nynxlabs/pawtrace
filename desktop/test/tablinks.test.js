"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { linkSettings, parseKey, isKey, tabId, startTabLinks } = require("../tablinks");
const { wsServer } = require("./e2e/wsserver");

async function until(what, fn) {
  for (let i = 0; i < 250; i++) {
    const v = fn();
    if (v) return v;
    await new Promise((r) => setTimeout(r, 20));
  }
  throw new Error(`timed out: ${what}`);
}
/** The service, the app's side of it, and which pages are open (select and isOpen answer from that). */
async function started(t, { reply, options = {}, settings = {} } = {}) {
  const service = await wsServer(reply);
  const open = new Set();
  const selected = [];
  const links = startTabLinks(
    { url: service.url, linkKey: "Ctrl+Shift+Y", ...settings },
    { select: async (p) => open.has(p) && !!selected.push(p), isOpen: async (p) => open.has(p), retryMs: 20, ...options },
  );
  t.after(() => (links.stop(), service.close()));
  const conn = await until("connected", () => service.connections[0]);
  return { service, links, open, selected, conn, last: (kind, c = conn) => c.got.filter((m) => m.t === kind).at(-1) };
}
const page = (p, title = p) => ({ path: `pawtrace:${p}`, title });

test("off without settings, and only over wss or this machine's loopback", () => {
  const none = { select: async () => false, isOpen: async () => false };
  assert.equal(startTabLinks(undefined, none), null);
  for (const url of [undefined, "", "links.example", "http://127.0.0.1/ws", "ws://links.example/ws", "ws://127.0.0.1.example/ws"]) assert.equal(linkSettings({ url }), null, url);
  for (const url of ["wss://links.example/ws", "ws://127.0.0.2:9/ws", "ws://localhost:9/ws", "ws://[::1]:9/ws"]) assert.ok(linkSettings({ url }), url);
});

test("the link key", () => {
  const press = (key, mods = {}) => ({ type: "keyDown", key, control: false, meta: false, shift: false, alt: false, isAutoRepeat: false, ...mods });
  const key = parseKey("Ctrl+Shift+Y");
  assert.ok(isKey(key, press("Y", { control: true, shift: true })));
  assert.ok(!isKey(key, press("y", { control: true })));
  assert.ok(!isKey(key, press("Y", { control: true, shift: true, alt: true })));
  assert.ok(!isKey(key, { ...press("Y", { control: true, shift: true }), type: "keyUp" }));
  assert.ok(!isKey(parseKey(undefined), press("Y", { control: true, shift: true })));
  assert.equal(parseKey("Y"), null); // a plain letter would take it from typing
});

test("ids: the page, a trace's file, and short ones for long paths", () => {
  assert.equal(tabId(page("paper/demo")), "pawtrace:paper/demo");
  assert.equal(tabId({ path: "pawtrace:digitize/abc", key: "0123456789abcdef" }), "trace:0123456789abcdef");
  const long = "a/".repeat(200);
  assert.match(tabId({ path: long }), /^page:[0-9a-f]{32}$/);
  assert.notEqual(tabId({ path: long }), tabId({ path: `${long}b` }));
});

test("every window's tabs in one list, over one connection", async (t) => {
  const { links, conn, service, last } = await started(t);
  assert.match(conn.url, /^\/ws\?device=here&app=pawtrace&client=[\w-]+$/);
  assert.equal(conn.headers.origin, undefined);
  void links.tabs("", [page("overview", "Overview")], []);
  void links.tabs("2", [page("digitize/s1", "Doe 2020 · Fig. 1")], []);
  await until("both", () => last("tabs")?.tabs.length === 2);
  assert.deepEqual(last("tabs").tabs[1], { id: "pawtrace:digitize/s1", title: "Doe 2020 · Fig. 1", url: "pawtrace:digitize/s1" });
  void links.tabs("2", [page("digitize/s1", "renamed")], []);
  await until("renamed", () => last("tabs").tabs[1].title === "renamed");
  links.drop("2");
  await until("window gone", () => last("tabs").tabs.length === 1);
  assert.equal(last("closed"), undefined);
  assert.equal(service.connections.length, 1);
});

test("selects by id, a reopened trace included, and says when it isn't there", async (t) => {
  const { links, conn, open, selected, last } = await started(t);
  const trace = (id) => ({ ...page(`digitize/${id}`, "Fig. 1"), key: "0123456789abcdef" });
  const ask = async (id, req) => {
    conn.send({ t: "activate", req, tab: { id }, reveal: true });
    return until("answer", () => conn.got.find((m) => m.t === "result" && m.req === req));
  };
  open.add("pawtrace:digitize/old");
  void links.tabs("", [trace("old")], []);
  assert.equal((await ask("trace:0123456789abcdef", 1)).found, true);
  open.clear();
  void links.tabs("", [], []); // the server restarted: the old session is unknown
  assert.deepEqual(await ask("trace:0123456789abcdef", 2), { t: "result", req: 2, found: false, tab: null });
  open.add("pawtrace:digitize/new");
  void links.tabs("2", [trace("new")], []);
  const again = await ask("trace:0123456789abcdef", 3);
  assert.deepEqual([again.found, again.tab.url], [true, "pawtrace:digitize/new"]);
  assert.deepEqual(selected, ["pawtrace:digitize/old", "pawtrace:digitize/new"]);
  assert.equal((await ask("pawtrace:nothing", 4)).found, false);
  assert.equal(last("closed"), undefined);
});

test("closed is only what no window has any more", async (t) => {
  const { links, open, last } = await started(t);
  open.add("pawtrace:moved");
  await links.tabs("", [page("stays")], [page("moved"), page("gone")]);
  await until("closed", () => last("closed"));
  assert.deepEqual(last("closed").ids, ["pawtrace:gone"]);
});

test("reconnects with the list it has, also when the service goes silent", async (t) => {
  const { service, links, conn, last } = await started(t, { options: { quietMs: 300 } });
  await links.tabs("", [page("overview")], []);
  conn.drop();
  await new Promise((r) => conn.socket.once("close", r));
  await links.tabs("", [page("overview")], [page("shut")]); // closed while the service is away
  const second = await until("again", () => service.connections[1]);
  await until("told late", () => last("closed", second)?.ids.join() === "pawtrace:shut");
  await until("the list again", () => last("tabs", second)?.tabs.length === 1);
  second.send({ t: "ping" });
  await until("pong", () => last("pong", second));
  await until("a third after the silence", () => service.connections[2]);
});

test("the link key's answer in words", async (t) => {
  let answer;
  const { links, last } = await started(t, { reply: (msg, c) => msg.t === "toggle" && c.send({ ...answer, req: msg.req }) });
  await links.tabs("", [page("overview", "Overview")], []);
  await until("listed", () => last("tabs")?.tabs.length);
  answer = { t: "toggled", linked: true, chat: { title: "plots" } };
  assert.equal(await links.toggle("pawtrace:overview"), "Linked to “plots”");
  assert.deepEqual(last("toggle").target, { id: "pawtrace:overview", title: "Overview", url: "pawtrace:overview" });
  answer = { t: "toggled", linked: false };
  assert.equal(await links.toggle("pawtrace:overview"), "Unlinked");
  answer = { t: "error", msg: "no chat yet" };
  assert.equal(await links.toggle("pawtrace:overview"), "Not linked: no chat yet");
  assert.equal(await links.toggle(null), "Nothing to link in this tab");
});

test("the packaged app has every file main.js loads", () => {
  const dir = path.join(__dirname, "..");
  const { files } = require("../package.json").build;
  for (const [, name] of fs.readFileSync(path.join(dir, "main.js"), "utf8").matchAll(/require\("\.\/([\w-]+)"\)/g)) assert.ok(files.includes(`${name}.js`), name);
});
