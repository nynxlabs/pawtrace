// pawtrace desktop: windows over `pawtrace serve` (docs/api.md). A window shows whatever front end
// the server serves at /, so a new front end needs no change here.
//
//   pawtrace                         local: start `pawtrace serve` for the last project (or pick a folder)
//   pawtrace --project DIR           local, for DIR
//   pawtrace --remote [FILE]         remote: a helper on the machine with the data opened a loopback tunnel to
//                                    this machine and wrote the server URL to FILE (default
//                                    $XDG_RUNTIME_DIR/pawtrace/remote.json); the app follows the file
//   PAWTRACE_URL=http://127.0.0.1:P/?t=…  pawtrace    an already running server
//
// Settings (no secrets) live in <config>/pawtrace/desktop.json: {"project", "command": ["pawtrace"],
// "serveArgs": [...], "bounds", "windowSeams", "tabLinks"}. `command` is how to run pawtrace here (e.g. ["uv", "run", "--project",
// "/path/to/pawtrace", "pawtrace"]); serveArgs go after `pawtrace serve <project>` (e.g. --notes DIR);
// windowSeams turns on shared window edges with neighbouring apps (seams.js; off without it), tabLinks
// lets a service of yours list the open tabs and switch to one (tablinks.js; off without it).
// A second copy for testing needs a settings folder of its own (on Linux: XDG_CONFIG_HOME), or it saves over this one.
//
// Several windows: tabs move between them (the tab menu, or dragged out), each window keeps its own.
// The first one is the main window (id ""), later ones are "2", "3", …. Closing a window while others
// stay hands its tabs to the main one (or, for the main one, to the one used last). A trace's unsaved
// clicks go along (digitize.html); what can't is asked about before a window closes or the app quits.
// Commands from outside (`pawtrace open`) come through the server (commands.js).
//
// Secrets stay in memory: the token is held by this process and added to the server's requests
// (X-Pawtrace-Token), never put in a URL the page keeps. On Linux Chromium's own profile (cache,
// history, local storage) goes to $XDG_RUNTIME_DIR, a RAM-backed folder, and the page's session is
// in-memory everywhere.
"use strict";

const { app, BrowserWindow, Menu, dialog, ipcMain, session, shell } = require("electron");
const fs = require("node:fs");
const path = require("node:path");
const conn = require("./connection");
const { followCommands } = require("./commands");
const { loadConfig, updateConfig } = require("./config");
const { deviceClassOf, userAgentSuffix } = require("./device");
const { startSeams } = require("./seams");
const { startTabLinks } = require("./tablinks");

const PARTITION = "pawtrace"; // no "persist:" prefix: in-memory
const TITLE_BAR_HEIGHT = 40; // the frameless window's title row height (densk-core title-bar mode), as in densk
const configDir = path.join(app.getPath("appData"), "pawtrace");
const configFile = path.join(configDir, "desktop.json");

// Chromium's profile in RAM where the OS gives us a RAM folder (before anything touches userData).
const ram = conn.runtimeDir();
if (ram) {
  fs.mkdirSync(ram, { recursive: true, mode: 0o700 });
  app.setPath("userData", path.join(ram, "desktop-profile"));
  app.setPath("sessionData", path.join(ram, "desktop-profile"));
}
app.commandLine.appendSwitch("disable-features", "MediaRouter");

function flag(name) {
  const i = process.argv.indexOf(name);
  if (i < 0) return { present: false };
  const next = process.argv[i + 1];
  return { present: true, value: next && !next.startsWith("--") ? next : undefined };
}

const config = loadConfig(configFile);
const remote = flag("--remote");
const projectFlag = flag("--project");
const mode = process.env.PAWTRACE_URL ? "url" : remote.present ? "remote" : "local";
const sessionFile = remote.value || conn.defaultSessionFile();

const MAX_WINDOWS = 4; // each keeps a change stream open, and Chromium allows 6 connections to one server
// A window opened by a command has this title until it's on screen, so a window manager that focuses new
// windows can be told not to (match the initial title).
const QUIET_TITLE = "pawtrace (background)";
const windows = new Map(); // BrowserWindow → {id, seams, opening, closing, quiet, title}
let lastFocused = null;
let nextId = 2;
let leaving = false; // the app is quitting, and may
let stopCommands = () => {};
let links = null; // the tab links connection, when the settings ask for one
let server = null; // {origin, token, child?}
let background = "#1c1c1c";
let tokenFor = { origin: null, token: null }; // what the request hook adds

const live = () => [...windows.keys()].filter((w) => !w.isDestroyed());
const byId = (id) => live().find((w) => windows.get(w).id === id);
const staying = () => live().filter((w) => !windows.get(w).closing); // where tabs can still go
const mainWindow = () => byId("") || live()[0];
const current = () => (live().includes(lastFocused) ? lastFocused : mainWindow());

async function waiting(message) {
  const file = path.join(__dirname, "waiting.html");
  await Promise.all(
    live().map(async (w) => {
      if (!w.webContents.getURL().startsWith("file:")) await w.loadFile(file).catch(() => {});
      await w.webContents.executeJavaScript(`document.getElementById("msg").textContent = ${JSON.stringify(message)}`).catch(() => {});
    }),
  );
}

// Whether the server answers: /api/health does no project work, so a server busy building a big view
// still answers at once (servers before it: /api/meta). The timeout only catches a server that's gone.
const PROBE_TIMEOUT_MS = 10000;
async function reachable(s) {
  const probe = (route) =>
    fetch(`${s.origin}${route}`, { headers: { "X-Pawtrace-Token": s.token }, signal: AbortSignal.timeout(PROBE_TIMEOUT_MS) });
  try {
    const r = await probe("/api/health");
    return r.ok || (r.status === 404 && (await probe("/api/meta")).ok);
  } catch {
    return false;
  }
}

async function show(s) {
  stopCommands();
  stopCommands = followCommands(s, runCommand);
  server = s;
  tokenFor = { origin: s.origin, token: s.token };
  try {
    const r = await fetch(`${s.origin}/api/theme`, { headers: { "X-Pawtrace-Token": s.token } });
    const snap = await r.json(); // {available, theme: {colors}} (densk-core's theme snapshot)
    const cls = deviceClassOf(app.userAgentFallback);
    const oled = snap && snap.oled && (typeof snap.oled[cls] === "boolean" ? snap.oled[cls] : snap.oled.desktop === true);
    const bg = oled ? "#000000" : snap && snap.available && snap.theme && snap.theme.colors && snap.theme.colors.bg;
    if (typeof bg === "string" && /^#[0-9a-f]{6}$/i.test(bg)) {
      background = bg;
      for (const w of live()) w.setBackgroundColor(bg);
    }
  } catch {
    /* default colour */
  }
  // A page may refuse to go (a trace whose clicks aren't saved): it stays as it is.
  await Promise.all(live().map((w) => w.loadURL(`${s.origin}/`).catch(() => {})));
}

// remote: follow the session file; reconnect when it changes or the server stops answering.
async function followRemote() {
  let current = null; // the server on screen, as origin|token
  const missing = `Waiting for the pawtrace server.\n\nA helper on the machine with your data writes its address to\n${sessionFile}\nThis window connects on its own once it's there.`;
  await waiting(missing);
  for (;;) {
    if (leaving || !live().length) return;
    const s = conn.readSessionFile(sessionFile);
    const key = s ? `${s.origin}|${s.token}` : null;
    if (!s) {
      if (current !== null) await waiting(missing);
      current = null;
    } else if (await reachable(s)) {
      if (key !== current) {
        current = key;
        await show(s);
      }
    } else if (current !== null || key !== current) {
      current = null;
      await waiting("The pawtrace server isn't answering. Waiting for it…");
    }
    await new Promise((r) => setTimeout(r, 2500));
  }
}

async function startLocal() {
  let project = projectFlag.value || config.project;
  if (!project || !fs.existsSync(path.join(project, "pawtrace.yaml"))) {
    await waiting("Pick a pawtrace project folder (the one with pawtrace.yaml).");
    const pick = await dialog.showOpenDialog(mainWindow(), { title: "Open a pawtrace project", properties: ["openDirectory"] });
    if (pick.canceled || !pick.filePaths[0]) return app.quit();
    project = pick.filePaths[0];
  }
  config.project = project;
  updateConfig(configFile, { project });
  const command = Array.isArray(config.command) && config.command.length ? config.command.map(String) : ["pawtrace"];
  const args = Array.isArray(config.serveArgs) ? config.serveArgs.map(String) : [];
  await waiting(`Starting pawtrace serve for ${project}…`);
  try {
    const s = await conn.startLocal({ command, project, args, log: (line) => process.stderr.write(line) });
    s.child.on("exit", () => {
      if (!leaving) void waiting("pawtrace serve stopped. Reopen the app to start it again.");
    });
    await show(s);
  } catch (err) {
    await waiting(`${err.message}\n\nInstall pawtrace (pip install pawtrace) or set "command" in\n${configFile}`);
  }
}

function buildMenu() {
  Menu.setApplicationMenu(
    Menu.buildFromTemplate([
      {
        label: "File",
        submenu: [
          {
            label: "Open project…",
            visible: mode === "local",
            click: () => {
              void inTurn(() =>
                quit(() => {
                  config.project = undefined;
                  updateConfig(configFile, { project: undefined });
                  app.relaunch();
                }),
              );
            },
          },
          { label: "Open settings file", click: () => void shell.openPath(configFile) },
          { type: "separator" },
          { role: "quit", registerAccelerator: process.platform === "darwin" }, // Ctrl+Q is the page's close-tab key
        ],
      },
      { role: "editMenu" },
      {
        label: "View",
        // F5 reloads: Ctrl+R is the page's replace-tab key, Ctrl+0 its last-tab key.
        submenu: [{ role: "reload", accelerator: "F5" }, { role: "toggleDevTools" }, { type: "separator" }, { role: "zoomIn" }, { role: "zoomOut" }, { role: "togglefullscreen" }],
      },
    ]),
  );
}

// -- the windows' pages (web/src/App.tsx `pawtraceWindow`) --------------------------------------------

/** Calls `pawtraceWindow.<name>(…args)` in a window's page once it's there; rejects after `ms`. */
function inPage(w, name, args = [], ms = 10000) {
  const call = `new Promise((done, fail) => {
    const until = Date.now() + ${ms};
    const go = () => {
      const page = window.pawtraceWindow;
      if (page) Promise.resolve().then(() => page[${JSON.stringify(name)}](...${JSON.stringify(args)})).then(done, fail);
      else if (Date.now() < until) setTimeout(go, 50);
      else fail(new Error("the page isn't ready"));
    };
    go();
  })`;
  let timer;
  const late = new Promise((_, reject) => (timer = setTimeout(() => reject(new Error("the window isn't answering")), ms)));
  return Promise.race([w.webContents.executeJavaScript(call, true), late]).finally(() => clearTimeout(timer));
}
const hasPage = (w) => !!server && !w.isDestroyed() && w.webContents.getURL().startsWith(`${server.origin}/`);
const openTabs = (w, paths, activate) => inPage(w, "openTabs", [paths, activate]).catch(() => false);

/** Each window hears of the others, for the tab menu's "Move to …". */
function tellWindows() {
  const label = (w) => (windows.get(w).id === "" ? "main window" : `window ${windows.get(w).id} (${w.getTitle()})`);
  for (const w of live()) {
    const others = live().filter((o) => o !== w && !windows.get(o).opening);
    w.webContents.send("pawtrace:windows", others.map((o) => ({ id: windows.get(o).id, label: label(o) })));
  }
}

/** A new window holding `paths`, shown once they're in it; null when it can't be. `quiet`: it doesn't take focus. */
async function openWindow(paths, { quiet = false } = {}) {
  if (!server || leaving || windows.size >= MAX_WINDOWS) return null;
  const near = current();
  const at = near ? near.getNormalBounds() : {};
  const w = createWindow({ ...at, x: at.x === undefined ? undefined : at.x + 40, y: at.y === undefined ? undefined : at.y + 40 }, String(nextId++), quiet);
  const loaded = await w.loadURL(`${server.origin}/`).then(() => true, () => false);
  if (!loaded || !(await openTabs(w, paths, false)) || w.isDestroyed()) {
    if (!w.isDestroyed()) w.destroy();
    return null;
  }
  windows.get(w).opening = false;
  reveal(w, quiet);
  tellWindows();
  return w;
}

function reveal(w, quiet) {
  if (!quiet) return w.show();
  w.showInactive();
  setTimeout(() => {
    if (w.isDestroyed()) return;
    windows.get(w).quiet = false;
    w.setTitle(windows.get(w).title);
    tellWindows();
  }, 1000);
}

/** Asks every window's page `name` about the tab on `path` (asked rather than remembered: tabs move); true when one says so. */
async function anyPage(name, path) {
  const usable = live().filter((w) => hasPage(w) && !windows.get(w).opening);
  return (await Promise.all(usable.map((w) => inPage(w, name, [path], 2000).catch(() => false)))).includes(true);
}
async function toggleLink(w) {
  const text = await links.toggle(await inPage(w, "active", [], 2000));
  await inPage(w, "toast", [text], 2000);
}

/** `pawtrace open`: pages into a window, in the background unless `show`. A page open in some window stays there. */
async function runCommand({ do: what, pages, window: where, show: front }) {
  if (what !== "open") throw new Error(`this pawtrace app can't do ${JSON.stringify(what)}`);
  const usable = staying().filter((w) => !windows.get(w).opening);
  if (!usable.length) throw new Error("the app is closing");
  const holding = new Map();
  for (const w of usable) {
    if (hasPage(w)) for (const p of await inPage(w, "tabs").catch(() => [])) if (!holding.has(p)) holding.set(p, w);
  }
  const idOf = (w) => windows.get(w).id || "main";
  const already = pages.filter((p) => holding.has(p)).map((page) => ({ page, window: idOf(holding.get(page)) }));
  const fresh = pages.filter((p) => !holding.has(p));
  let target = null;
  if (fresh.length) {
    if (where === "main") target = usable.find((w) => windows.get(w).id === "") || usable[0];
    else if (where === "second") target = usable.filter((w) => windows.get(w).id !== "").at(-1) || null;
    else if (where !== "new") {
      target = usable.find((w) => windows.get(w).id === where);
      if (!target) throw new Error(`no window ${where}`);
    }
    if (target ? !(await openTabs(target, fresh, front)) : !(target = await openWindow(fresh, { quiet: !front }))) {
      throw new Error(windows.size >= MAX_WINDOWS ? `the app has its ${MAX_WINDOWS} windows open already` : "the window didn't open them");
    }
  }
  if (front) {
    if (!fresh.length) {
      target = holding.get(pages.at(-1));
      await openTabs(target, [pages.at(-1)], true);
    }
    raise(target);
  }
  return { window: target ? idOf(target) : already[0].window, opened: fresh, already };
}

function raise(w) {
  if (!w || w.isDestroyed()) return;
  if (w.isMinimized()) w.restore();
  w.show();
  w.focus();
}

// -- closing and quitting --------------------------------------------------------------------------------

/** Asks before losing `what` (tab titles); true = go ahead. */
async function mayLose(w, what, quitting) {
  if (!what.length) return true;
  const kept = mode === "local" ? "They'll be lost." : "Clicks in a trace stay on the pawtrace server until it restarts (Figures, Open digitize sessions). Anything else is lost.";
  const { response } = await dialog.showMessageBox(w, {
    type: "warning",
    title: "pawtrace",
    message: `Not saved: ${what.join(", ")}`,
    detail: kept,
    buttons: ["Keep it open", quitting ? "Quit anyway" : "Close anyway"],
    defaultId: 0,
    cancelId: 0,
  });
  return response === 1;
}
const STUCK = "a window that isn't answering";
/** Asks a window's page `name`; `none` when it has no pawtrace front end in it, `stuck` when it hangs. */
async function askPage(w, name, none, stuck) {
  if (!hasPage(w)) return none;
  const there = await Promise.race([w.webContents.executeJavaScript("!!window.pawtraceWindow", true), new Promise((r) => setTimeout(r, 5000, null))]).catch(() => null);
  if (there === null) return stuck;
  return there ? inPage(w, name).catch(() => stuck) : none;
}
const unsavedOf = (w) => askPage(w, "unsaved", [], [STUCK]);

async function closeWindow(w) {
  if (w.isDestroyed()) return;
  const others = live().filter((o) => o !== w && hasPage(o) && !windows.get(o).opening);
  if (!others.length || !hasPage(w)) {
    if (await mayLose(w, await unsavedOf(w), false)) gone(w);
    return;
  }
  const left = await askPage(w, "handOff", { paths: [], unsaved: [], problem: null }, { paths: [], unsaved: [STUCK], problem: STUCK });
  const to = others.find((o) => windows.get(o).id === "") || (others.includes(lastFocused) ? lastFocused : others[0]);
  // Something can't go along: ask, and with a yes the tabs go without it.
  if (left.problem && !(await mayLose(w, left.unsaved, false))) return void (await inPage(w, "release").catch(() => {}));
  const moved = !left.paths.length || (await openTabs(to, left.paths, false));
  if (moved || (await mayLose(w, left.unsaved, false))) gone(w);
  else await inPage(w, "release").catch(() => {});
}
/** Closes for real, past the page's own "unsaved" guard: what it held is handed over or given up. */
function gone(w) {
  if (!w.isDestroyed()) w.destroy();
}

async function quit(first = () => {}) {
  const what = (await Promise.all(live().map(unsavedOf))).flat();
  if (!(await mayLose(current(), [...new Set(what)], true))) return;
  leaving = true;
  first();
  if (byId("")) saveBounds(byId(""));
  app.quit();
}
function saveBounds(w) {
  config.bounds = w.getNormalBounds();
  updateConfig(configFile, { bounds: config.bounds });
}

// One at a time, so two windows closing together don't hand their tabs to each other.
let closing = Promise.resolve();
const inTurn = (fn) => (closing = closing.then(fn).catch((err) => console.error(err)));

// -- a window ----------------------------------------------------------------------------------------------

function createWindow(bounds, id, quiet = false) {
  const w = new BrowserWindow({
    title: quiet ? QUIET_TITLE : "pawtrace",
    width: bounds.width || 1280,
    height: bounds.height || 850,
    x: bounds.x,
    y: bounds.y,
    backgroundColor: background,
    autoHideMenuBar: true,
    titleBarStyle: "hidden", // the front end draws the title row
    icon: [path.join(process.resourcesPath || "", "icon.png"), path.join(__dirname, "resources", "icon.png")].find((f) => fs.existsSync(f)),
    show: false,
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, sandbox: true, partition: PARTITION, spellcheck: false },
  });
  const state = { id, seams: null, opening: id !== "", closing: false, quiet, title: "pawtrace" };
  windows.set(w, state);
  if (process.platform === "darwin") w.setWindowButtonVisibility(false);
  w.on("page-title-updated", (event, title) => {
    state.title = title;
    if (state.quiet) event.preventDefault();
    setImmediate(tellWindows);
  });
  w.on("focus", () => (lastFocused = w));
  w.on("close", (event) => {
    if (id === "") saveBounds(w);
    if (leaving) return void setImmediate(() => gone(w));
    event.preventDefault();
    if (state.closing) return;
    state.closing = true;
    void inTurn(() => closeWindow(w)).finally(() => (state.closing = false));
  });
  state.seams = startSeams(w, config.windowSeams, (payload) => {
    if (!w.isDestroyed()) w.webContents.send("pawtrace:seams", payload);
  });
  w.on("closed", () => {
    if (state.seams) state.seams.stop();
    windows.delete(w);
    if (links) links.drop(id);
    if (lastFocused === w) lastFocused = null;
    tellWindows();
  });
  // Caught here, not in the page, so it also works from inside a digitize page's frame.
  w.webContents.on("before-input-event", (event, input) => {
    if (!links || !links.isLinkKey(input) || !hasPage(w)) return;
    event.preventDefault();
    toggleLink(w).catch((err) => console.error(`pawtrace: link key: ${err.message}`));
  });
  // Stay on the server: anything else opens in the system browser (http and https only).
  const external = (url) => {
    if (/^https?:\/\//i.test(url)) void shell.openExternal(url);
  };
  w.webContents.setWindowOpenHandler(({ url }) => {
    external(url);
    return { action: "deny" };
  });
  w.webContents.on("will-navigate", (event, url) => {
    if (!server || !url.startsWith(server.origin + "/")) {
      event.preventDefault();
      external(url);
    }
  });
  return w;
}

async function main() {
  if (!app.requestSingleInstanceLock()) {
    leaving = true;
    return app.quit();
  }
  app.on("second-instance", () => raise(current()));
  await app.whenReady();
  app.userAgentFallback = app.userAgentFallback + userAgentSuffix(app.getPath("home"));
  const ses = session.fromPartition(PARTITION);
  // The token rides on every request to the server, and only to it.
  ses.webRequest.onBeforeSendHeaders((details, cb) => {
    const headers = details.requestHeaders;
    if (tokenFor.origin && details.url.startsWith(tokenFor.origin + "/")) headers["X-Pawtrace-Token"] = tokenFor.token;
    cb({ requestHeaders: headers });
  });
  ses.setPermissionRequestHandler((_wc, permission, cb) => cb(permission === "clipboard-sanitized-write"));

  const sender = (event) => {
    const w = BrowserWindow.fromWebContents(event.sender);
    return w && windows.has(w) ? w : null;
  };
  const seamsOf = (event) => (sender(event) ? windows.get(sender(event)).seams : null);
  ipcMain.on("pawtrace:info", (event) => {
    const w = sender(event);
    event.returnValue = { version: app.getVersion(), mode, platform: process.platform, titleBarHeight: TITLE_BAR_HEIGHT, windowId: w ? windows.get(w).id : "" };
  });
  ipcMain.on("pawtrace:show", (event) => raise(sender(event)));
  ipcMain.on("pawtrace:reconnect", () => {
    if (server) void show(server);
  });
  ipcMain.handle("pawtrace:seams", (event) => (seamsOf(event) ? seamsOf(event).current() : { left: false, right: false, joinedLeft: false, joinedRight: false }));
  ipcMain.on("pawtrace:tab-edges", (event, edges) => {
    if (seamsOf(event) && edges && typeof edges === "object") seamsOf(event).setEdges(edges);
  });
  ipcMain.on("pawtrace:tabs", (event, now, closed) => {
    const w = sender(event);
    if (links && w && event.senderFrame === event.sender.mainFrame) void links.tabs(windows.get(w).id, now, closed);
  });
  ipcMain.on("pawtrace:windows-listen", () => tellWindows());
  // Tabs of one window into another (`to`: its id) or a new one (null); resolves whether they're there.
  ipcMain.handle("pawtrace:move-tabs", async (event, paths, to) => {
    const from = sender(event);
    // the window's own page only, never a frame in it (a digitize page)
    if (!from || event.senderFrame !== event.sender.mainFrame || !hasPage(from)) return false;
    if (!Array.isArray(paths) || !paths.length || paths.length > 500 || !paths.every((p) => typeof p === "string" && p && p.length <= 4096)) return false;
    if (to === null) return !!(await openWindow(paths));
    const target = typeof to === "string" ? byId(to) : null;
    return !!target && target !== from && staying().includes(target) && hasPage(target) && openTabs(target, paths, true);
  });

  links = startTabLinks(config.tabLinks, { select: (path) => anyPage("select", path), isOpen: (path) => anyPage("has", path) });
  const win = createWindow(config.bounds || {}, "");
  win.once("ready-to-show", () => {
    if (!process.env.PAWTRACE_DESKTOP_SCREENSHOT) win.show();
  });
  buildMenu();

  // Test hook: capture the window to a PNG once the front end has loaded, then quit (no window shown).
  const shot = process.env.PAWTRACE_DESKTOP_SCREENSHOT;
  if (shot) {
    win.webContents.on("did-finish-load", () => {
      if (win.webContents.getURL().startsWith("file:")) return;
      setTimeout(async () => {
        const img = await win.webContents.capturePage();
        fs.writeFileSync(shot, img.toPNG());
        app.quit();
      }, Number(process.env.PAWTRACE_DESKTOP_SCREENSHOT_DELAY || 2500));
    });
  }

  if (mode === "url") {
    const s = conn.parseServerUrl(process.env.PAWTRACE_URL);
    delete process.env.PAWTRACE_URL;
    if (!s) await waiting("PAWTRACE_URL must be a loopback pawtrace URL with ?t=<token>.");
    else await show(s);
  } else if (mode === "remote") {
    void followRemote();
  } else {
    await startLocal();
  }
}

app.on("before-quit", (event) => {
  if (leaving || !live().length) return void (leaving = true);
  event.preventDefault(); // ask first (closing and quitting, above)
  void inTurn(quit);
});
app.on("will-quit", () => {
  stopCommands();
  if (links) links.stop();
  if (server && server.child) server.child.kill("SIGTERM");
});
app.on("window-all-closed", () => app.quit());
main().catch((err) => {
  dialog.showErrorBox("pawtrace couldn't start", String((err && err.stack) || err));
  app.quit();
});
