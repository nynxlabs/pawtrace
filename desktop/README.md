# pawtrace desktop

Desktop windows over `pawtrace serve` ([docs/api.md](../docs/api.md)). The shell is small on
purpose: it finds or starts a server, keeps the session token in memory, and shows whatever
front end that server serves at `/`. So when the front end changes, the app doesn't.
That front end is pawtrace's web app on densk-core (`../web/`). The preload also hands the page
densk-core's desktop bridge, so the tab strip becomes the frameless window's title row.

Electron, plain CommonJS (no build step for the shell), Apache-2.0 like the rest of the repo.

## Running it

```bash
cd desktop
npm install
npm start                         # local mode: pick a project folder the first time
npx electron . --project ../path/to/project
npx electron . --remote           # remote mode (below)
```

**Local mode** (the default) starts `pawtrace serve <project>` itself and stops it on quit.
The app remembers the project. How to run pawtrace and any extra `serve` flags go in the
settings file, `<config>/pawtrace/desktop.json` (on Linux `~/.config/pawtrace/desktop.json`):

```json
{
  "project": "/home/me/research/my-project",
  "command": ["uv", "run", "--project", "/home/me/src/pawtrace", "pawtrace"],
  "serveArgs": ["--notes", "/home/me/notes/my-project", "--edit-cmd", "myeditor {path}"]
}
```

Without `command`, the app runs `pawtrace` from `PATH`.

**Remote mode** (`--remote [FILE]`) is for data that lives on another machine. A helper on
that machine runs `pawtrace serve`, opens an ssh tunnel *to this machine's loopback*
(`ssh -R 127.0.0.1:P:127.0.0.1:P`), and writes the server URL to the session file over ssh:
`{"url": "http://127.0.0.1:P/?t=<token>"}`. The default file is
`$XDG_RUNTIME_DIR/pawtrace/remote.json`. The app follows that file: it connects when the
file appears, reconnects when it changes, and waits while the server is unreachable. The
machine with the data starts the connection, so this one needs no ssh key and no open
port, and nothing listens beyond loopback on either end.

**An already running server:** `PAWTRACE_URL=http://127.0.0.1:P/?t=<token> pawtrace`.

## Several windows

Right-click a tab for **Move to new window**, **Move this and tabs to the right to new window** and
**Move to main window** (or whichever other window is open), or drag a tab out of the window. Each
window keeps its own tabs. Closing one while others are open gives its tabs back: to the main window,
or, when it's the main window that closes, to the one used last. A window that gives its last tab
away closes. Four windows at most: each keeps a connection open, and Chromium allows six per server.

**Unsaved clicks move with a trace.** The digitize page keeps its state on the server, in memory only
(the clicks, axis values, undo steps and view), so the page in the other window carries on where this
one was. If that can't be done (the server is away, or the same trace changed in two windows), the tab
stays and says so. Edited files are saved before a move; settings with edits must be saved first. The
last window, and quitting, ask before anything unsaved is lost. A trace's clicks also survive closing
its tab: open it again from Figures, *Open digitize sessions*, until the server stops.

**Opening tabs from outside:** `pawtrace open` ([docs/api.md](../docs/api.md) § The desktop app) asks
the app through its server. It works in the background by default. A window opened that way has the
title `pawtrace (background)` until it's on screen. Wayland lets the window manager decide what gets
focus, so on one that focuses new windows, add a rule that doesn't for that initial title.

## What stays where

- **The token** is held by the main process and added to requests for the server's origin
  only (`X-Pawtrace-Token`). The page never gets it in a URL, so it isn't in history.
  Local mode reads it from `serve`'s URL file and deletes the file at once.
- **The session file** belongs in RAM: `$XDG_RUNTIME_DIR` is a tmpfs on Linux. Write it
  with mode 0600.
- **Chromium's profile** (cache, local storage, history) goes to `$XDG_RUNTIME_DIR` on
  Linux, and the page's session is in-memory on every platform, so nothing from a session
  is left on disk. Tabs and preferences that should survive go through the server's
  `/api/state`, on the machine with the data.
- **The settings file** holds paths and the window size, never secrets.
- Navigation stays on the server. Other links open in the system browser (http and https only).

## Machine identity (optional)

If `~/.config/pawtrace/device.json` exists (`{"name": "laptop1", "class": "laptop"}`), the
window's User-Agent ends with `PawtraceDevice/<name> PawtraceDeviceClass/<class>`, and the front
end sizes itself for that device class (a theme file's `laptop` blocks, [docs/api.md](../docs/api.md)
§ Theme file). The front end also takes the `NynxDeviceClass/<class>` token other apps' windows
send. `~/.config/nynx/device.json` (same shape) is also read if present. Without either file,
nothing changes.

## Window seams (optional)

If you tile pawtrace beside other apps that share its colours, the window can drop its outline
on the side it shares with them, and when the touching tab on either side is the active one,
the two windows draw one shared line between them (each draws half). It's off unless
`windowSeams` is in the settings file:

```json
{
  "windowSeams": {
    "neighborsDir": "{runtime}/my-seams",
    "edgesDir": "{runtime}/my-tab-edges"
  }
}
```

- **Linux:** something you run (for example a small service on your window manager's IPC)
  writes `<neighborsDir>/<pid>.json` for each window, keyed by the app's main process id:
  `{"left": bool, "right": bool, "leftPid": int|null, "rightPid": int|null}`. `left`/`right`
  say that side touches a partner app; `leftPid`/`rightPid` name it. It may add
  `"window": addr, "windows": {addr: {"screenLeft": bool, "screenRight": bool}}` to say which
  sides are the monitor's edge. For an app with several windows, each `windows` record also holds that
  window's own `left`/`right`/`leftPid`/`rightPid`, `"active"` is the focused window's address, and
  `"window"` the only one showing (null when several are; the top-level sides are about it). Without
  those records, a second window turns the seams off.
- **Windows:** pawtrace asks the komorebi tiling window manager (`komorebic state`) and treats
  the windows of `"apps": ["other.exe", …]` as partners. `"komorebic"` sets the path (default:
  from `PATH`).
- **Shared lines:** with `edgesDir`, pawtrace writes `<edgesDir>/<id>.json` =
  `{"left": bool, "right": bool}` (its first / last tab is active at that edge; id = pid on
  Linux, window handle on Windows) and reads its neighbour's. Without `edgesDir` you get the
  dropped outline only. On Linux one file stands for the whole app, so while two of its windows show,
  it says neither edge is active and each window draws its own line.

`{runtime}` is `$XDG_RUNTIME_DIR` (else the OS temp folder), `{tmp}` the OS temp folder, and a
leading `~` your home. The files hold booleans and ids only, no titles or content. Not on macOS.
Code: `seams.js`.

## Tab links (optional)

If you run something that links to tabs in your apps (from a chat, a note, a launcher), pawtrace can tell
it which tabs are open and switch to one when asked. It's off unless `tabLinks` is in the settings file:

```json
{
  "tabLinks": {
    "url": "wss://links.example/ws",
    "app": "pawtrace",
    "linkKey": "Ctrl+Shift+Y"
  }
}
```

The app opens one WebSocket to `url`, with `?app=<app>&client=<random id>` added, for all its windows. It
sends no `Origin` header and no credentials, so the service decides who may connect by the network it's
on (don't put a secret in `url`: the settings file is plain text). The titles and paths of your open tabs go over it, so `ws://`
is only accepted for this machine's loopback. It reconnects by itself, also after 90 seconds without a
message, so the service should send a `ping` more often than that. Messages are JSON text:

| | |
|--|--|
| app → service | `{t: "tabs", tabs: [{id, title, url}]}`: every window's open tabs, on connect and on every change |
| | `{t: "closed", ids}`: tabs the user closed (not when a tab moves, a window hands its tabs over, or the app quits) |
| | `{t: "result", req, found, tab}`: the answer to `activate` |
| | `{t: "toggle", target: {id, title, url}, req}`: the link key was pressed on that tab |
| | `{t: "pong"}` |
| service → app | `{t: "activate", req, tab: {id}}`: bring that tab to the front of whichever window has it |
| | `{t: "toggled", req, linked, chat: {title}}` or `{t: "error", req, msg}`: the answer to `toggle`, shown as a short message |
| | `{t: "ping"}` |

`activate` never raises or focuses the window: the window's title is its front tab's title, so the service or
your window manager can find the right one. It only switches to tabs that are open; it can't open or read
anything. A tab's `id` is its page (`pawtrace:paper/<id>`, or a file's path in the tree), so it stays the same
across windows and restarts. `url` is always the page. A digitize session ends with the server, so its tab's id goes by the
file it writes instead (`trace:<key>`): once that trace is open again after a restart, the id
works again. Until then there's no such tab. Code: `tablinks.js`, `../web/src/tablinks.ts`.

## Building

```bash
npm run dist:linux          # release/linux-unpacked (x64)
npm run dist:linux-arm64    # release/linux-arm64-unpacked
npm run dist:win            # release/win-unpacked
npm run dist:mac            # release/mac-arm64 (unsigned)
npm test                    # plain node: connection, commands, seams, tab links
npm run test:windows        # the real app with several windows, on a private X server (Linux, xvfb)
```

The window has no frame, and the front end draws its own title row. Keys follow the front
end's tab keys: Ctrl+Q, Ctrl+R and Ctrl+0 belong to the page, so reload is F5. For a
test, `PAWTRACE_DESKTOP_SCREENSHOT=out.png` captures the window once the front end has
loaded, then quits without showing it.
