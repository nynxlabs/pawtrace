// The desktop app with several windows, for real: this file is an Electron main process that starts a
// `pawtrace serve` on a throwaway project, loads ../../main.js and drives its windows with mouse events.
//   npm run test:windows        (Linux: on a private X server, nothing shows on the screen)
"use strict";
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const zlib = require("node:zlib");
const { app, BrowserWindow, dialog } = require("electron");
const { wsServer } = require("./wsserver");

const repo = path.resolve(__dirname, "../../..");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "pawtrace-windows-"));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(what, fn, ms = 10000) {
  const end = Date.now() + ms;
  for (;;) {
    const v = await Promise.resolve().then(fn).catch(() => null);
    if (v) return v;
    if (Date.now() > end) throw new Error(`timed out: ${what}`);
    await sleep(40);
  }
}

// -- a project with one paper and a panel with two figures ---------------------------------------------
function png(w, h) {
  const row = Buffer.alloc(1 + w * 3, 230);
  row[0] = 0;
  const chunk = (tag, data) => {
    const body = Buffer.concat([Buffer.from(tag), data]);
    const out = Buffer.alloc(8 + body.length);
    out.writeUInt32BE(data.length, 0);
    body.copy(out, 4);
    out.writeUInt32BE(zlib.crc32(body), 4 + body.length);
    return out;
  };
  const head = Buffer.alloc(13);
  head.writeUInt32BE(w, 0);
  head.writeUInt32BE(h, 4);
  head.set([8, 2, 0, 0, 0], 8);
  return Buffer.concat([Buffer.from("\x89PNG\r\n\x1a\n", "latin1"), chunk("IHDR", head), chunk("IDAT", zlib.deflateSync(Buffer.concat(Array(h).fill(row)))), chunk("IEND", Buffer.alloc(0))]);
}
const root = path.join(tmp, "proj");
fs.mkdirSync(path.join(root, "papers/demo/panels"), { recursive: true });
fs.writeFileSync(path.join(root, "fig.png"), png(400, 300));
fs.writeFileSync(path.join(root, "papers/demo/notes.txt"), "a note\n");
fs.writeFileSync(path.join(root, "pawtrace.yaml"), "pawtrace: 1\nname: t\nprofile: minimal\n");
fs.writeFileSync(path.join(root, "papers/demo/spec.yaml"), "paper: {title: Demo, authors: [Jane Doe], year: 2020}\nitems: []\n");
const figure = (label) => `  "${label}":\n    x: {ticks: [0, 100]}\n    y: {ticks: [0, 40]}\n    series: {line: "the line"}\n`;
fs.writeFileSync(path.join(root, "papers/demo/panels/fig1.yaml"), `figure:\n  image: fig.png\nfigures:\n${figure("Fig. 1")}${figure("Fig. 2")}`);

// -- everything of the app's own goes to the throwaway folder --------------------------------------------
for (const d of ["run", "config"]) fs.mkdirSync(path.join(tmp, d), { mode: 0o700 });
process.env.XDG_RUNTIME_DIR = path.join(tmp, "run");
app.setPath("appData", path.join(tmp, "config"));
const urlFile = path.join(tmp, "serve.url");
const env = { ...process.env, XDG_CONFIG_HOME: path.join(tmp, "config"), XDG_STATE_HOME: path.join(tmp, "state") };
const serve = spawn("uv", ["run", "--project", repo, "pawtrace", "serve", root, "--write-checkout", "--url-file", urlFile], { cwd: repo, env, stdio: ["ignore", "ignore", "inherit"] });
const asked = []; // the app's own dialogs, answered here
let answer = 0;
dialog.showMessageBox = async (_w, o) => (asked.push(o.message), { response: answer });
dialog.showErrorBox = (title, text) => finish(new Error(`${title}: ${text}`));

let finished = false;
function finish(err) {
  if (finished) return;
  finished = true;
  serve.kill("SIGTERM");
  fs.rmSync(tmp, { recursive: true, force: true });
  if (err) console.error(err);
  console.log(err ? "windows: FAILED" : "windows: all ok");
  app.exit(err ? 1 : 0);
}
process.on("unhandledRejection", finish);
setTimeout(() => finish(new Error("took over 90 s")), 90000);

// -- driving a window --------------------------------------------------------------------------------------
const page = (w, js) => w.webContents.executeJavaScript(js);
const tabs = (w) => page(w, "window.pawtraceWindow.tabs()");
const titles = (w) => page(w, `[...document.querySelectorAll(".tab .tab-title")].map((t) => t.textContent.trim())`);
const frameOf = (w, id) => until(`trace ${id}`, () => w.webContents.mainFrame.framesInSubtree.find((f) => f.url.includes(`/dz/${id}/`)));
const inTrace = async (w, id, js) => (await frameOf(w, id)).executeJavaScript(js);
const click = (w, x, y, button = "left") => {
  for (const type of ["mouseMove", "mouseDown", "mouseUp"]) w.webContents.sendInputEvent({ type, x: Math.round(x), y: Math.round(y), button, clickCount: 1 });
};
const spot = (w, sel, text = "") =>
  until(`${sel} ${text}`, () => page(w, `(() => { const e = [...document.querySelectorAll(${JSON.stringify(sel)})].find((e) => e.textContent.includes(${JSON.stringify(text)})); if (!e) return null; const r = e.getBoundingClientRect(); return r.width ? [r.x + r.width / 2, r.y + r.height / 2] : null; })()`));
async function menu(w, tab, item) {
  click(w, ...(await spot(w, ".tab", tab)), "right");
  const at = await spot(w, "[role=menuitem]", item);
  click(w, ...at);
}
async function traceClick(w, id, fx, fy) {
  const f = await page(w, `(() => { const r = [...document.querySelectorAll("iframe.pt-frame")].find((f) => f.src.includes("/dz/${id}/")).getBoundingClientRect(); return [r.x, r.y]; })()`);
  const s = await inTrace(w, id, `(() => { const r = document.querySelector("#stage").getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; })()`);
  const n = await inTrace(w, id, "undoStack.length");
  click(w, f[0] + s[0] + fx * s[2], f[1] + s[1] + fy * s[3]);
  await until("the click lands", () => inTrace(w, id, `undoStack.length > ${n}`));
}
const clicks = (w, id) => inTrace(w, id, "JSON.stringify([S.cal, S.series, dirty, undoStack])");
const ready = (w, id) => until(`trace ${id} is up`, () => inTrace(w, id, "!!SESSION && !!pix"));

const front = (w) => page(w, `document.querySelector(".tab.active .tab-title").textContent.trim()`);

async function steps(origin, token, service) {
  const post = async (route, body) => {
    const r = await fetch(origin + route, { method: "POST", headers: { "X-Pawtrace-Token": token, "Content-Type": "application/json" }, body: JSON.stringify(body) });
    return { status: r.status, ...(await r.json()) };
  };
  const [main] = await until("the main window", () => BrowserWindow.getAllWindows().length && BrowserWindow.getAllWindows());
  await until("the overview", async () => (await tabs(main)).includes("pawtrace:overview"));
  const start = async (figure) => (await post("/api/digitize/start", { mode: "new", panel: "demo/fig1", figure })).id;
  const [a, b] = [await start("Fig. 1"), await start("Fig. 2")];
  const [A, B] = [a, b].map((id) => `pawtrace:digitize/${id}`);
  const others = () => BrowserWindow.getAllWindows().filter((w) => w !== main);

  // from outside, in the background: the tab being read stays in front
  const opened = await until("the app takes commands", async () => {
    const r = await post("/api/app/open", { pages: [`digitize/${a}`, B] });
    return r.status === 200 && r;
  });
  assert.deepEqual([opened.window, opened.opened], ["main", [A, B]]);
  assert.equal(await page(main, `document.querySelector(".tab.active .tab-title").textContent.trim()`), "Overview");
  await until("tabs named by figure", async () => (await titles(main)).join() === "Overview,Doe 2020 · Fig. 1,Doe 2020 · Fig. 2");
  console.log("ok   opened from outside, named by figure");

  // unsaved clicks move with the tab
  click(main, ...(await spot(main, ".tab", "Fig. 1")));
  await ready(main, a);
  for (const at of [[0.2, 0.8], [0.8, 0.8], [0.2, 0.75], [0.2, 0.2], [0.4, 0.5], [0.6, 0.4]]) await traceClick(main, a, ...at);
  const before = await clicks(main, a);
  assert.equal(JSON.parse(before)[1][0].points.length, 2);
  assert.equal(JSON.parse(before)[2], true);
  await menu(main, "Fig. 1", "Move to new window");
  const second = await until("a second window", () => others()[0]);
  await until("it left the main window", async () => !(await tabs(main)).includes(A));
  assert.deepEqual(await tabs(second), [A]);
  await ready(second, a);
  assert.equal(await clicks(second, a), before);
  assert.deepEqual(fs.existsSync(path.join(root, "papers/demo/digitization")), false);
  console.log("ok   a trace with unsaved clicks moved to a new window, undo steps included");

  // and back, with one more; the window that gave its last tab away closes
  await traceClick(second, a, 0.7, 0.3);
  const more = await clicks(second, a);
  await menu(second, "Fig. 1", "Move to main window");
  await until("the empty window closed", () => !others().length);
  await ready(main, a);
  assert.equal(await clicks(main, a), more);
  assert.deepEqual(asked, []);
  console.log("ok   and back to the main window");

  // refused when its clicks can't be kept
  await inTrace(main, a, "window.realApi = api; api = async () => { throw new Error('offline'); }; 0");
  await menu(main, "Fig. 1", "Move to new window");
  await until("it says why", () => page(main, `document.body.textContent.includes("Save it first")`));
  assert.ok((await tabs(main)).includes(A) && !others().length);
  await inTrace(main, a, "api = window.realApi; 0");
  await traceClick(main, a, 0.5, 0.6); // it takes clicks again
  assert.equal(JSON.parse(await clicks(main, a))[1][0].points.length, 4);
  console.log("ok   stays, and says to save, when its clicks can't be kept");

  // dragged out, then the window closed: its tabs come back
  const [x, y] = await spot(main, ".tab", "Fig. 1");
  // (Electron drops injected mouse events outside the window, which a real held button does deliver: those are made in the page.)
  const pointer = (type, mx, my) => page(main, `window.dispatchEvent(new PointerEvent("${type}", { pointerId: 1, pointerType: "mouse", clientX: ${mx}, clientY: ${my}, bubbles: true })); 0`);
  const held = await clicks(main, a);
  await page(main, `document.elementFromPoint(${x}, ${y}).dispatchEvent(new PointerEvent("pointerdown", { pointerId: 1, pointerType: "mouse", button: 0, clientX: ${x}, clientY: ${y}, bubbles: true })); 0`);
  await pointer("pointermove", x, y + 12);
  await pointer("pointermove", x, -40);
  await pointer("pointerup", x, -40);
  const dragged = await until("a window for the dragged tab", () => others()[0]);
  await until("it left", async () => !(await tabs(main)).includes(A));
  await ready(dragged, a);
  assert.equal(await clicks(dragged, a), held);
  dragged.close();
  await until("the window closed", () => !others().length);
  assert.ok((await tabs(main)).includes(A));
  // not looked at here yet, and still known to hold unsaved clicks
  assert.deepEqual(await page(main, "window.pawtraceWindow.unsaved()"), ["Doe 2020 · Fig. 1"]);
  click(main, ...(await spot(main, ".tab", "Fig. 1")));
  await ready(main, a);
  assert.equal(await clicks(main, a), held);
  assert.deepEqual(asked, []);
  console.log("ok   dragged out; closing the second window gave its tabs back");

  // several at once, and a named window from outside
  await menu(main, "Fig. 2", "tabs to the right to new window");
  const pair = await until("a window for both", () => others()[0]);
  await until("both left", async () => (await tabs(main)).join() === "pawtrace:overview");
  assert.deepEqual(await tabs(pair), [B, A]);
  const more2 = await post("/api/app/open", { pages: [B, "reviews"], window: "second" });
  assert.deepEqual([more2.opened, more2.already.map((h) => h.page)], [["pawtrace:reviews"], [B]]);
  assert.deepEqual(await tabs(pair), [B, A, "pawtrace:reviews"]);
  const third = await post("/api/app/open", { pages: ["figures"], window: "new" });
  assert.deepEqual([third.status, others().length], [200, 2]);
  assert.equal((await post("/api/app/open", { pages: ["settings"], window: "77" })).error, "no window 77");
  console.log("ok   several at once; second and new windows from outside");

  // tab links (tablinks.js): one list for every window, and a tab selected in whichever window has it
  const link = await until("the links service has a connection", () => service.connections[0]);
  const listed = () => link.got.filter((m) => m.t === "tabs").at(-1).tabs;
  await until("every window's tabs", () => listed().map((t) => t.title).sort().join() === "Doe 2020 · Fig. 1,Doe 2020 · Fig. 2,Figures,Overview,Reviews");
  assert.deepEqual(link.got.filter((m) => m.t === "closed"), []); // moves and closed windows so far, and no tab closed
  const fig1 = listed().find((t) => t.title === "Doe 2020 · Fig. 1");
  assert.match(fig1.id, /^trace:[0-9a-f]{16}$/);
  const focused = BrowserWindow.getFocusedWindow();
  const select = async (id, req) => {
    link.send({ t: "activate", req, tab: { id }, reveal: true });
    return until("the answer", () => link.got.find((m) => m.t === "result" && m.req === req));
  };
  assert.notEqual(await front(pair), fig1.title);
  assert.deepEqual(await select(fig1.id, 1), { t: "result", req: 1, found: true, tab: fig1 });
  assert.equal(await front(pair), fig1.title);
  await until("the window's title says so", () => pair.getTitle() === fig1.title);
  assert.equal(await front(main), "Overview");
  assert.equal(BrowserWindow.getFocusedWindow(), focused);
  assert.equal((await select("pawtrace:paper/none", 2)).found, false);
  // the link key, pressed inside the digitize page's frame
  click(pair, ...(await spot(pair, ".tab", "Fig. 1")));
  await ready(pair, a);
  await inTrace(pair, a, "window.focus(); 0");
  pair.webContents.sendInputEvent({ type: "keyDown", keyCode: "Y", modifiers: ["control", "shift"] });
  assert.deepEqual((await until("the key arrives", () => link.got.find((m) => m.t === "toggle"))).target, fig1);
  await until("it says so", () => page(pair, `document.body.textContent.includes("Linked to “a chat”")`));
  // a tab closed for good is told
  await post("/api/app/open", { pages: ["settings"], window: "main" });
  await until("listed", () => listed().some((t) => t.id === "pawtrace:settings"));
  await menu(main, "Settings", "Close");
  await until("closed", () => link.got.some((m) => m.t === "closed" && m.ids.join() === "pawtrace:settings"));
  assert.ok(!listed().some((t) => t.id === "pawtrace:settings"));
  link.got.length = 0;
  console.log("ok   tab links: listed, selected in the window that has it, linked by key, closed");

  // a file edit stuck in a conflict isn't dropped with its window: it asks, and stays
  const note = path.join(root, "papers/demo/notes.txt");
  const flat = (nodes) => nodes.flatMap((n) => (n.dir ? flat(n.dir) : [n.path]));
  const file = await until("the file in the tree", async () => flat(await (await fetch(`${origin}/api/tree`, { headers: { "X-Pawtrace-Token": token } })).json()).find((p) => p.endsWith("demo/notes.txt")));
  const editor = others().find((w) => w !== pair);
  await post("/api/app/open", { pages: [file], window: third.window, show: true });
  await until("the editor", () => page(editor, `!!document.querySelector(".tab-pane:not([hidden]) .cm-content[contenteditable=true]")`));
  await page(editor, `document.querySelector(".tab-pane:not([hidden]) .cm-content").focus(); 0`);
  fs.writeFileSync(note, "changed elsewhere\n");
  await editor.webContents.insertText("typed here ");
  await until("the edit is held", async () => (await page(editor, "window.pawtraceWindow.unsaved()")).includes("notes.txt"));
  editor.close();
  await until("it asked", () => asked.length === 1);
  await sleep(200);
  assert.match(asked.pop(), /notes\.txt/);
  assert.equal(editor.isDestroyed(), false);
  answer = 1;
  editor.close();
  await until("closed on a yes", () => editor.isDestroyed());
  assert.ok((await tabs(main)).includes("pawtrace:figures")); // the rest went along
  answer = 0;
  asked.length = 0;
  console.log("ok   closing a window with an edit in conflict asks first");

  // closing the main window hands over too; saving in the window the trace moved to writes the file
  main.close();
  await until("the main window closed", () => main.isDestroyed());
  const all = (await Promise.all(BrowserWindow.getAllWindows().map(tabs))).flat();
  assert.ok(all.includes("pawtrace:overview"), all.join());
  click(pair, ...(await spot(pair, ".tab", "Fig. 1")));
  await ready(pair, a);
  await inTrace(pair, a, "save()");
  assert.equal(await inTrace(pair, a, "dirty"), false);
  assert.equal(fs.readdirSync(path.join(root, "papers/demo/digitization")).length, 1);
  await traceClick(pair, a, 0.45, 0.45);

  // quitting asks first
  app.quit();
  await until("it asked", () => asked.length === 1);
  assert.match(asked[0], /Doe 2020 · Fig\. 1/);
  await sleep(200);
  assert.equal(BrowserWindow.getAllWindows().length, 1);
  console.log("ok   saved in the other window; quitting asks about unsaved clicks, and stays");
  answer = 1;
  app.once("will-quit", (event) => {
    event.preventDefault();
    finish(asked.length === 2 ? null : new Error(`asked ${asked.length} times`));
  });
  app.quit();
}

void (async () => {
  const url = new URL((await until("pawtrace serve", () => fs.existsSync(urlFile) && fs.readFileSync(urlFile, "utf8").trim(), 30000)));
  process.env.PAWTRACE_URL = url.href;
  const service = await wsServer((msg, c) => msg.t === "toggle" && c.send({ t: "toggled", req: msg.req, linked: true, chat: { title: "a chat" } }));
  fs.mkdirSync(path.join(tmp, "config/pawtrace"), { recursive: true });
  fs.writeFileSync(path.join(tmp, "config/pawtrace/desktop.json"), JSON.stringify({ tabLinks: { url: service.url, linkKey: "Ctrl+Shift+Y" } }));
  require("../../main.js");
  await app.whenReady();
  await steps(url.origin, url.searchParams.get("t"), service);
})().catch(finish);
