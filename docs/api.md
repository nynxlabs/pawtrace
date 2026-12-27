# `pawtrace serve`: the local JSON API

`pawtrace serve` is the backend for pawtrace's web front end, and for anything else that
wants pawtrace's views over HTTP. It serves two things:

- **pawtrace views:** the overview, papers, notes and forms, figures and provenance,
  built from the project's plain files on every request;
- **a host interface:** spaces, files (list / stat / read / write), "open in my editor" and
  a small state store. A front end's host adapter implements its file, settings and
  persistence hooks with these.

The front end ([web/](../web/README.md), built on densk-core) is a static build, committed in
`src/pawtrace/webui/app/` and served at `/`: `index.html`, `assets/`, `pdfjs/` and its license
notices. Those files load without the token, since they hold no project data; every data route
needs it. Without a build the server shows a small placeholder page, and
`--frontend DIR` serves another build. The desktop app (`desktop/`) shows `/` and adds the token
to every request itself. Nothing here calls a model.

## Running it

```bash
pawtrace serve [PROJECT]... [--notes [NAME=]DIR]... [--edit-cmd 'CMD {path}'] [--read-only | --write-checkout]
               [--theme FILE] [--by NAME] [--frame-ancestor ORIGIN]... [--port N] [--url-file PATH]
```

The server binds `127.0.0.1` only. Each run makes a new random token, and the server URL is
`http://127.0.0.1:<port>/?t=<token>`. We print the URL only to a terminal. Under systemd or a
pipe, `--url-file` writes it to a 0600 file for the front end (or its launcher) to read.
Settings that belong to one machine can also go in `$XDG_CONFIG_HOME/pawtrace/ui.yaml`
(`edit_cmd`, `theme`, `by`, `frame_ancestors`, `read_only`, `write_checkout`, `branches`,
`hide`, `projects.<name>.notes`), never in the project. `hide` is a list of file or folder
name globs (`["__init__.py", "*.pyc"]`) that the file tree, `/api/files/list` and find skip;
a hidden file still opens by its path. A project's own `projects.<name>.hide` wins over the
machine-wide list.

```bash
uv run pawtrace serve                                   # the project around the current folder
uv run pawtrace serve ../myproject --notes ~/notes/myproject --edit-cmd 'myeditor {path}' --url-file /run/user/1000/pawtrace.url
uv run pawtrace serve ../projA ours=~/notes/ours ../projB --notes projA=~/notes/a --notes projB=~/notes/b   # a workspace, one server
```

It writes only when asked: a file in a writable space, an overlay PNG, a digitization, a task, or its
own settings.

The front end has tabs, split panes, a sidebar over the notes folders and checkouts, viewers and
editors for PDF, markdown, code and images, and pawtrace's own pages (overview, papers, panels,
reviews, figures, digitize). Review forms open in the editor, so marking one is editing it, with a
conflict check against other editors. The desktop app ([desktop/](../desktop/README.md)) starts
`pawtrace serve` for a local project, or follows a server on another machine through a loopback
tunnel, and keeps the session token in memory.

### Several projects: a workspace

`pawtrace serve projA ours=~/notes projB` serves a workspace from one server, with one token:
several projects, and notes-only folders given as `NAME=DIR`, side by side in the order given. Any
other argument must be a project (a folder in or under a `pawtrace.yaml`), so a project whose config
went missing stops serve instead of turning into plain notes. At least one entry must be a project.

- **One tree.** With more than one entry, the file routes at the root (`/api/tree`, `/api/file`,
  `/api/events`, `/api/find`) show every entry as a top folder, in that order. A project's folder
  is its usual one (`<project>/<slug>/…`). A notes-only folder is one top folder called NAME
  (`<name>/…`), writable unless `--read-only`. pawtrace's own folder (`pawtrace/`: `settings.yaml`
  and the docs) comes first, unless a notes-only folder is named `pawtrace`. That
  folder then *is* pawtrace's own and takes its place in the order: its files sit at `pawtrace/…`
  beside `settings.yaml`, and pawtrace's docs move to `pawtrace/repo/…`, read-only unless
  `--write-checkout` (they're files of the pawtrace checkout). Symlinks that leave a folder are
  never shown or served. Two top folders with the same name are refused.
- **Views per project.** Each project's views and its own tree are under `/p/<slug>/`, where the
  slug is its `name:` made URL-safe (`/p/<slug>/api/figures?co=…`). The first project is also
  served without the prefix, so a one-project front end or tool works unchanged. A route under an
  unknown project answers 404 (after the token check).
- **One window.** The front end has one address, `/`: it shows every entry, and page loads under
  `/p/<slug>/` redirect there. Its pages for one project are `pawtrace:@<slug>/…` tabs, and its
  Figures page lists every project's queue, references and digitize form under the project's name.
- **`/api/meta`** adds `entries: [{kind: project|folder, name, slug, tree}]` (the workspace in
  order; `tree` is the entry's top tree path; `slug` is null for a folder) and
  `projects: [{name, slug}]`, with this project's `slug` and `base` (its prefix, `""` for the first).
- **Flags.** `--notes DIR` goes to the project whose folder holds DIR (with one project, always to
  it); `--notes NAME=DIR` names the project. The other flags are for every entry, and
  `projects.<name>.…` in `ui.yaml` still sets one project's own.
- **Shared state.** The `/f/<key>` image keys, the `/dz/<id>/` digitize sessions and the plotting
  lock are shared, so those URLs need no prefix; `/api/figures` lists only its own project's
  sessions. Each project keeps its own state store and change stream.
- **One pawtrace version** serves them all. It reads each project's plain files and stored runs
  and never imports a project's own code, so the projects only need file formats that version reads.

### Theme file

`/api/theme` sends the colours and sizes from a JSON theme file, re-read when it changes. The file
is `--theme FILE` (or `theme` in `ui.yaml`), else `$PAWTRACE_THEME`, else
`$XDG_CONFIG_HOME/pawtrace/theme.json`; without one the front end keeps its built-in dark theme.
`$XDG_CONFIG_HOME/nynx-theme/active.json`, which has the same shape, is also read if present.

```json
{
  "id": "my-theme", "label": "My theme", "appearance": "dark", "updatedAt": 1763400000000,
  "colors": {"bg": "#1c1c1c", "sidebar": "#282828", "text": "#dadada", "accent": "#dadada", "link": "#a68af9"},
  "text": {"desktop": {"base": 13, "ui": 13, "uiLg": 14, "uiSm": 12, "uiXs": 11, "ui2xs": 10, "meta": 11,
                       "timestamp": 10, "chat": 13, "code": 12, "chatMeta": 10, "tiny": 9}},
  "oled": {"desktop": false, "laptop": true}
}
```

Only `colors` is required (`#rrggbb` values; missing keys keep the built-in ones); `syntax`
colours code. `text`, `layout`, `tabs`, `window` and `oled` hold one block per device class
(`desktop`, `laptop`, `tablet`, `phone`); a `text` block counts only with all its keys, in whole px,
and a laptop without a block uses the desktop's. The desktop app names its class from
`~/.config/pawtrace/device.json` ([desktop/README.md](../desktop/README.md)).

## Guards

- `Host` must be `127.0.0.1`, `localhost` or `::1` (with any port), otherwise 403. This
  blocks DNS rebinding.
- Data routes (`/api/…`, `/f/…`, `/dz/…`) need the token, from any of: the `X-Pawtrace-Token`
  header; `?t=` on a URL; or the session cookie. Loading any front-end page with `?t=<token>` sets
  the cookie (`pawtrace_<port>`, HttpOnly, SameSite=Strict, no expiry, so it ends with the
  browser session) and redirects to the same page without the token, so the address bar,
  history and the page's scripts never hold it. The front end's own requests (fetch,
  EventSource, pdf.js ranges, images) then carry it by themselves. Otherwise 403.
- POST bodies must be `Content-Type: application/json` and a JSON object (otherwise 415 or
  400), at most 32 MiB.
- Responses carry `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer` and `Cross-Origin-Resource-Policy: same-origin`. File
  bodies (`/api/files/read`, `/f/*`) get `Content-Security-Policy: …; sandbox`.
- Errors are `{"error": "…"}` with a 4xx/5xx status.

## densk's file API (what the front end uses)

The front end is densk-core's workbench, and the core's `createHttpHost()` talks to these routes
as they are. They show one tree: each notes folder and each checkout is a top-level folder, named
by its label and addressed by a slug (`notes`, `main`, `feature-x`, …; `/api/meta`'s
`spaces[].tree`). The pawtrace views give every file's tree path as `file.tree`.

| Method | Path | Returns / does |
|---|---|---|
| GET | `/api/tree` | `[{name, path, dir?}]`: notes folders first, then checkouts; hidden files and symlinks that leave a space are left out |
| GET | `/api/file?path=P` | the bytes. Text files (markdown, code, data, text) carry `x-version` (their sha256) and `x-densk-writable` (`1`/`0`). One `Range: bytes=…` gives 206 / 416 (pdf.js) |
| PUT | `/api/file?path=P` | body = the new text (UTF-8, up to 8 MiB), `x-base-version: <version read>` or `new`. 200 `{version}`; 409 `{error, version}` when the file changed (or exists, for `new`), with the version on disk now; 403 for a read-only space or a generated file |
| GET | `/api/events` | server-sent events: `change` `{paths, tree, all?}` (a watcher polls the spaces every 1.5 s), `theme` (a snapshot, when the theme file changes); a keep-alive comment every 15 s |
| GET | `/api/find?q=&limit=` | `[{path}]`, file names that start with the query first |
| GET | `/api/theme` | densk-core's theme snapshot: `{available: true, rev, theme: {id, colors, syntax}, text?, layout?, tabs?}` from the theme file, or `{available: false}` |

`/api/tree?path=` (lazy folders), `/api/backlinks`, `/api/mounts` and `/api/git/*` answer 404
(not offered).

## Space-addressed file access

### Spaces

Every file lives in a **space**, addressed by a path relative to the space's root:

- `co:<id>`: one checkout of the project (the git worktrees that hold a `pawtrace.yaml`;
  `co:0` is the one the server was started on);
- `notes:<id>`: a notes folder given with `--notes` (intake and review forms, figure
  images, kept outside the repo).

Paths are resolved, symlinks included, and must stay inside the space. Hidden files and
folders are never listed or served. Notes folders are writable unless `--read-only`;
checkouts are read-only unless `--write-checkout`. Generated files (`STATUS.md`,
`QUESTIONS.md`, each paper's `SPEC.md`) are never writable.

| Method | Path | Returns / does |
|---|---|---|
| GET | `/api/spaces` | `{spaces: [{id, kind: checkout|notes, label, path, writable}]}` |
| GET | `/api/files/list?space=&path=` | one folder: `{space, path, entries: [{name, path, type: dir|file, mtime, size?, kind?}]}`; `kind` is `markdown`, `pdf`, `image`, `data`, `code`, `text` or `binary` |
| GET | `/api/files/stat?space=&path=` | `{name, path, type, mtime, size, kind, space, abspath, writable, sha256}` |
| GET | `/api/files/read?space=&path=` | the raw bytes with their content type, plus `X-Pawtrace-Sha256` and `X-Pawtrace-Mtime` headers (up to 64 MiB) |
| POST | `/api/files/write` | `{space, path, text, base_sha256}`: UTF-8 text, up to 8 MiB. `base_sha256` is the sha256 the editor read; `null` creates a new file. 409 when the file changed (or exists, or vanished), 403 when the space or file isn't writable, 404 when the folder doesn't exist. The write is atomic (temp file + rename); a symlinked path is written at its target, so the link stays. Returns `{space, path, sha256, mtime}` |
| POST | `/api/files/open` | `{space, path}`: runs `--edit-cmd` with `{path}` = the absolute path (argv, no shell); 409 when there's no `--edit-cmd` |
| GET | `/api/state?key=` | `{key, value}` (without `key`: `{state: {…}}`) |
| POST | `/api/state` | `{key, value}`: stores a JSON value (`null` deletes it). Keys are 1–64 chars of `a-z 0-9 . _ -`; each value is at most 256 KiB, the whole store at most 1 MiB. One 0600 file per project under `$XDG_STATE_HOME/pawtrace/ui/`, outside the project |
| GET | `/api/digitize/sessions` | `{sessions: [{id, name, unsaved, key}]}`: every open digitize session, whichever project's; `name` is the tab's title ("Doe 2024 · Fig. 6"), `unsaved` = it holds clicks that aren't in a file, `key` = a short hash of the file it writes, the same when that trace is opened again in a new session |
| GET | `/api/stamp?co=` | `{stamp, theme}`: both change when the project's files, the notes or the theme change, so a front end knows when to refetch |
| POST | `/api/quit` | stops the server |

### Which file routes to use

The front end uses densk's file API (above). The space-addressed routes here are for tools that
think in spaces (a checkout or a notes folder plus a path) and for `POST /api/files/open`, which
opens a file in the person's editor. Both enforce the same rules: they stay inside the spaces,
writes are compare-and-swap on the sha256, the read-only flags apply, and generated files are
never written.

## pawtrace views

`co` is a checkout id from `/api/meta` (default `"0"`).

The server keeps a project's layout (its git checkouts and the folders the file tree serves) between
requests: a changed `pawtrace.yaml` rebuilds it at once, and after 10 s it's rebuilt in the background
(a new worktree shows up then), so `/api/meta` and the file routes never wait on git. The views that
read the whole project (`home`, `paper`, `figures`, `review`, `notes`, `settings`) are built fresh, but
identical requests in flight share one build, and run records are read once while they're unchanged.

| Method | Path | Returns / does |
|---|---|---|
| GET | `/`, `/assets/…`, `/pdfjs/…` | the front end's files (no token; host check; strict CSP; unknown extensionless paths get `index.html`; `/app/…` redirects here) |
| GET | `/api/health` | `{ok: true, version}`: the server is up. No project work, so it answers at once while a view is being built (the desktop app's reachability probe) |
| GET | `/api/meta` | `{version, project, title, checkouts: [{id, label, branch, head, path}], notes: [{id, label, path}], spaces, can_edit, frame_ancestors, by, slug, base, projects: [{name, slug}], entries: [{kind, name, title?, slug, tree}]}` (§ Several projects) |
| GET | `/api/home?co=` | `{project, profile, modules_on, papers: [{id, title, year, stages: [{name, state, note}], replication: [{stage, label, how: blind or late or null, name, score}], items, items_by_status, candidates, open_items, open_questions, panels: {n, pass, fail, unchecked} (by the run each panel's score reads; one with only other runs is unchecked), rights: {license, access, ai_tools, redistribute, open_version, copy_url}, folder}]}`; `replication` is each replication stage's newest frozen score, every branch's, in order (`label` says when similar work was a blind pass or a late step); `folder` is the paper's folder in the file tree (null when the tree doesn't show it) |
| GET | `/api/overview?co=` | `pawtrace overview --json` for this machine's `by`, plus `can_write`: `{project, title, by (the grouping word), stages, here, me, papers: {id: {id, name, cite, role, title, confirmed, with, marks, branch (null: this checkout), blind, cells: {stage: null or {kind: frozen, tagged, live or word, label, score: {passed, required, run, panels}, word, branch, tag, at, shared, others}}, tasks: [{id, paper, text, detail, owner, who: you, other, open, later (nobody's, and waiting on another open task), job or authors, blocks, waits_on, link, status, quiet, by, agent?, at, updated, rev, history, auto?, list?, shared?, maybe_old?, also?, broken?}], verdicts: [{panel, run, saved, now, changed, why}], claims, problems}}, groups: [{id, name, paper, papers}], folded: [{role, papers}], recent: [{at, paper, who, agent, done: [{verb: finished, took, froze, traced or checked, what, score?, was?}]}], people: [{name, github, github_url, discord, discord_url, links: [{label, url}]}], problems}`. Tasks come in the order a row shows them. Kept while nothing it shows changes |
| GET | `/api/jobs?co=` | what runs for the project: `{sources: [{here, host, runner (a job runner is set), pending (not answered yet), known, problem, at (its last answer), others (how many jobs that aren't this project's; no names), jobs: [{id, name, state: running, paused, queued, failed, done or stopped, paper, panel, seeds, task, by, agent, queued_at, started_at, ended_at, active_s, position, reason, progress: {done, total}, exit_code, gpu, research, runs: {total, <state>: n} or null}]}]}`. Answers at once with what's known; asking keeps it fresh |
| GET | `/api/versions?co=` | `pawtrace versions --json`: `{repos: [{name, state: current, ahead, behind, diverged, unrelated, no-remote, no-shared, not-fetched or missing, clear, path, branch, head, changes, shared, remote, base, ahead, behind, fetched_at, command}], pawtrace: {pinned, installed, state: same, newer, older, different or unknown, clear} or null}`, as last fetched. `clear`: worth acting on |
| POST | `/api/versions/fetch` | `{co}` → the same after fetching the shared remotes, plus `errors`. Fetch only. Nothing else on the server ever fetches |
| POST | `/api/task` | `{co, action, paper, …}` as this machine's `by` (409 without one, 403 when the papers folder isn't writable here): `add` `{text, detail?, blocks?, waits_on?, link?}` (it starts open); `take`, `release`, `done`, `reopen` and `edit` `{text?, detail?, blocks?, waits_on?, link?}` take `{id, rev}` and answer 409 when the task isn't at that `rev` any more or is someone else's. Returns the task |
| GET | `/api/settings` | the Settings page's view of the user config (`ui.yaml`): `{values: {edit_cmd, theme, by, read_only, write_checkout, branches, frame_ancestors, hide, notes}, running, pending, overrides, version, exists, comments, writable, project, file}`; `notes` is this project's `projects.<name>.notes`; `running` is what serve runs with now (flags included); `pending` names saved keys that need a restart; 404 without a settings file, 400 when it doesn't parse |
| POST | `/api/settings` | `{values, version}` → the same view after a compare-and-swap write (`version`: the sha256 read, or `new`; 409 when it changed). Keys the page doesn't know and other projects are kept, empty values drop their key, comments are not kept. `edit_cmd` and `by` apply at once |
| GET | `/api/paper?co=&id=` | `{id, title, year, authors, stages, replication: {now: {label, base, skipped, deferred, reason} or null, scores: [as in home]}, rights, rights_lines, ai_never, items: [{id, kind, status, section, text, value, units, plain, entries}], statuses, entries, questions: [{…, status}], panels: [{id, title, runs, latest (what the score reads, or null: `id` is a run id, or `mean of seeds 0-15` for a mean, whose run ids are in `scored_runs`), note, scored_runs? (a mean's), gates_changed?, references_changed? (names), references_unreadable? (names: the file isn't here), gate_rules_changed? (text), carried?, other_run?: {run, source, config, seed, why, pass, n_passed, n_required} (the newest run when none is the score's), report: {pass, n_passed, n_required, gates: [{id, pass, required, check, inputs, why, error}], metrics}, overlay, overlay_path, overlay_file, paper_figure, paper_figure_note, references}], lint, summary}` |
| GET | `/api/notes` | `{roots, notes: [{root, rel, file, title, kind: review|interview|note, counts, total, mtime}]}` |
| GET | `/api/note?root=&rel=` | `{root, rel, path, file, title, text, images, kind, blocks: [{kind: mark|answer, id, head, start, line, end, options: [{label, checked}], choice, note}], counts, total}`; `start` / `line` / `end` are 1-based lines (block head, mark or answer line, last note line) |
| GET | `/api/figures?co=` | `{references: [{panel, paper, reference, ai_never, path, abspath, file, format, series, digitized_from, figure, provenance: {exists, series, method, tool, by, date, assist_used, image, reviewed_by, review_date, review_complete, residual, history, readme}, review: {state, detail, made}}], figures: [{root, rel, file, name, ext, size, path, url}], readmes: [{root, rel, file, title}], sessions, review}` (`review` = the `/api/review` object) |
| GET | `/api/review?co=` | `pawtrace review --json`: `{root, pending, unknown, items: [{paper, panel, kind, name, state, detail, figure, made, source, gates, path, ai_never, also?, command?, start?, problems?}], compare: [{paper, panel, figure, path, gates, start}], errors}`. `start` is the body for `/api/digitize/start` that opens the entry's guided check; `compare` lists figures a person traced whose gates still wait for a compare decision |
| GET | `/f/<key>?t=` | an image or PDF a view listed, by the opaque key in its `url` field (also for files outside every space, e.g. an images folder set with `${var}`) |
| POST | `/api/overlay` | `{co, panel}`: `pawtrace overlay` for the run the score reads, else the newest other one with a warning; returns `{out, run, url, file, warnings}` |
| POST | `/api/digitize/start` | `{co, mode: new|review, image: {root, rel}, panel, reference, figure, out, by, page, crop, options}` → `{id, title, name, out, note}`. The output must land in a checkout or a notes folder. `figure` (a label from the panel's `figures:` or its gates' `source.figure`) makes it a guided check: no image needed, `out` defaults to the gates' digitization file |
| GET/POST | `/dz/<id>/…` | one digitize session: its page (`/dz/<id>/?t=`), `image`, `api/session` (with `guide`, the step list, for a guided check), `api/draft` (the page's state, saved or not, in memory only, so it can carry on in another window: GET → `{rev, state}`; POST `{base, state}` → `{rev}`, or 409 `{error, rev}` when `base` isn't the newest rev), `api/place`, `api/preview`, `api/save` (409 `{error, conflict}` when the file changed outside the session: nothing is overwritten, this version is saved beside it as `conflict`), `api/compare` (guided check: `{figure, rows: [{gate, check, required, why, read, trace, passes, thresholds, suggest, suggest_note?, decided, error}], panel_sha256, digitization_sha256, can_decide}`), `api/decide` (`{gate, action: accept|keep, thresholds?, panel_sha256?, digitization_sha256?, note?}`: writes that gate in the panel YAML; refused for agent sessions, read-only servers, a changed panel or trace, and threshold changes on a preregistered panel), `api/quit` |

The digitize page is the one page the server still serves. A front end shows it in a frame.
Its CSP allows framing by this server's own origin and by any origin listed with
`--frame-ancestor` (wildcards are refused).

## The desktop app

Tabs can be opened in the running desktop app ([desktop/](../desktop/README.md)) from outside, for
example by a script that lines up figures to trace:

```bash
pawtrace open digitize/<session> paper/<id> --window new --url-file FILE   # or PAWTRACE_URL
```

`FILE` is what `pawtrace serve --url-file` wrote. It works in the background: tabs go to the end of the
window, the tab in front stays, and no window is raised unless `--show` is given.

| Method | Path | Returns / does |
|---|---|---|
| POST | `/api/app/open` | `{pages, window?, show?}` → `{window, opened: [page], already: [{page, window}]}` once the app has done it. `pages` (up to 50): pawtrace pages (`digitize/<id>`, `paper/<id>`, `panel/<paper>/<panel>`, `@<slug>/overview`, …, with or without `pawtrace:`) or files' tree paths. `window`: `main` (default), `second` (the newest other window, made if there's none), `new`, or an id from an earlier answer. A page that's open in some window stays there (`already`). 404 for an unknown page, session or file, 409 when no app is connected or it can't, 504 when it doesn't answer in 20 s |
| GET | `/api/app/events` | the app's side: server-sent `command` events `{id, do: "open", pages, window, show}`. With several apps connected, the newest gets them |
| POST | `/api/app/answer` | the app's answer: `{id, result}` or `{id, error}` |

**Review forms** in notes folders are markdown: a block per item with a bold head line
(``**`item.id`** · §2``) and a mark line (`- [ ] agree  - [ ] disagree  - [ ] unsure  note: …`).
An interview is bold question heads, each followed by `answer:`. `/api/note` gives each
block's line numbers, so a front end can show marks next to the text, or rewrite one mark
line and save with `/api/files/write`.
