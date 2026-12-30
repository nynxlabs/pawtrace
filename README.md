# pawtrace

> A tool that helps people and AI agents rebuild published papers faithfully, and checks each one against the original.

It tracks where every number came from: what the paper says, what had to be filled in, and what
ran. So anyone can see how faithful a rebuild is, and where it falls short.

We made pawtrace for [adaptive-dbs](https://github.com/nynxlabs/adaptive-dbs), our open hub for
adaptive deep brain stimulation research. The work it gathers is scattered across papers, and
rebuilding it is a job for a community. That's a lot of papers to rebuild, and pawtrace is how we
aim to get there sooner. The hub is its first use, but pawtrace isn't tied to brain stimulation:
we can rebuild other computational research with it too. To see it on real papers, go to
[worked examples](#worked-examples).

Built by [Devin Auch](https://github.com/wilzen3476) + [nezzy & nex](https://github.com/nynxkittens) at [nynxlabs](https://nynxlabs.com). [Contributors](CONTRIBUTORS.md).

pawtrace takes a paper from reading to checked figures and a faithfulness audit:
**intake → foundations → fill the gaps → build → run → check → audit**. It's a pipeline,
not a framework: the paper's model code (simulators, controllers, training loops) lives
in your project's repo; pawtrace records what the paper says, how each gap was filled,
what ran, and whether the results match the paper's figures.

Work in progress (v0.1: the core plus the extract, seed-stats, preregistration,
panel-claims and author-questions modules). Scope and design notes: `docs/design.md`.

## What's in the core

| piece | files | what it does |
| --- | --- | --- |
| spec + ledger | `papers/<paper>/spec.yaml`, `ledger.yaml` | every detail the paper states (with its section) or leaves out; the code-use policy; how each gap was filled, with source and reason; deviations proposed → tested → adopted |
| panel contract | `papers/<paper>/panels/<panel>.yaml` | names your function `fn(config, seed) -> data`, with a `paper_only` and an `adopted` config |
| run records | `runs/<paper>/<panel>/<id>.json` (gitignored) | one JSON per run, keyed by commit + config hash + seed |
| checkpoints | `pawtrace.checkpoint`, `pawtrace resume-check` | a long run saves its state as it goes and `pawtrace run` resumes it after a stop; the record says where it resumed; `resume-check` proves a killed-and-resumed run matches an unbroken one ([docs/checkpoints.md](docs/checkpoints.md)) |
| gates | `metrics:` + `gates:` in the panel YAML | a shared library of ops and checks; each panel's gates are config with explicit tolerances and a `why` |
| digitization formats | `references:` in the panel YAML | `curves-json`, `wpd-json`, `wpd-csv`, `engauge-csv`, `table-csv` and `json-table` (bars/tables) |
| digitizer | `pawtrace digitize` | trace a figure by hand in a local web page, or check and fix an existing digitization (`--review`); saves curves-json with provenance |
| review queue | `pawtrace review`, `source:` on references and gates | every figure value an agent made waits for a person's check; lint warns, `prereg freeze` refuses until then |
| overlays | `pawtrace overlay` | the run and the digitized paper on the same axes, versioned PNGs |
| overview | `pawtrace overview`, `pawtrace task list` | every paper's scores by stage and open tasks, from every branch |
| status | `pawtrace status --write` | a generated status page — never hand-edited |
| playbooks | `pawtrace playbook <stage>` | step-by-step instructions per stage that a person or an agent can follow alone |
| paper rights | `rights:` in `papers/<paper>/spec.yaml` | the paper's license, access terms, and what the project may do with its content; lint errors without it and when the rules don't allow what the project does |
| replication stages | `papers/<paper>/stages/`, `pawtrace stage`, `pawtrace code`, `pawtrace guard` | paper-only → similar-work → code → authors: each stage frozen (committed + tagged) and scored on the same gates, later stages add entries that point back instead of editing; a clean-room lock refuses paper-only writes from a context that has read the authors' code |

Optional modules (extract, sensitivity, preregistration, source log, dependency graph,
seed stats, paper tables, …) are listed by `pawtrace modules` and turned on in
`pawtrace.yaml`; profiles `minimal`, `standard`, `strict` are presets. Built so far:
the core plus extract, seed-stats, preregistration, panel-claims and author-questions;
the rest are registered so configs can already name them.

## Extraction (optional module)

The `extract` module (group `intake`; on in `standard` and `strict`) pulls a paper's
text, equations and figures out of its PDF, so they don't have to be retyped.

```bash
uv run pawtrace extract run smith2024 path/to/paper.pdf
uv run pawtrace extract show smith2024
uv run pawtrace extract seed smith2024 --kind equation --dry-run
```

- **output:** `papers/<paper>/source/` holds the PDF, `manifest.json` (backend, hashes,
  the rights snapshot, counts, warnings), `text.md`, `sections.json`, `equations.json`,
  `figures.json`, the equation and figure images, and `candidates.yaml`. The folder has
  its own `.gitignore` (`*`), and `pawtrace init` ignores `papers/*/source/` too.
- **seed:** adds candidate items to `spec.yaml` with `status: candidate` and a pointer to
  the extraction. Nothing is `stated` until a person reviews it. Lint warns on unreviewed
  candidates and on candidates seeded from an older extraction.
- **backends:**
  - `pdfium` (default): offline and CPU-only, using pypdfium2 (`uv sync --extra extract`).
    It reads text in reading order, drops running heads, finds numbered display
    equations (text and a PNG crop), and splits figures into panels by letter. It's a
    heuristic: scanned PDFs, unnumbered equations and unusual layouts need the other backend.
  - `command`: runs a PDF-to-markdown converter you installed (marker, MinerU, docling, or
    a script around a local OCR model). You set it as an argv list in `pawtrace.yaml`
    under `extract.command`, with `{pdf}` and `{out}`. `extract.formula_command` (with
    `{image}`) can fill in LaTeX for equation images from any backend. pawtrace never
    calls a model itself and needs no GPU or network.
- **rights:** extraction refuses without a `rights:` block. Extracted content stays local
  unless the paper's license or a recorded permission allows it.

## Digitizing figures by hand

`pawtrace digitize` is a small figure digitizer for people. It serves one page on
loopback (`127.0.0.1`, a random port, a session token in the URL) and writes curves-json,
which panels read as a reference like any other format. Everything stays local: no
model calls and no uploads, and the image itself is never written into the output.

```bash
uv run pawtrace digitize figs/fig3.png --out papers/smith2024/digitization/fig3.json
uv run pawtrace digitize paper.pdf --page 4 --crop 60,80,300,260 --out fig3.json   # PDF page + crop (points, top-left)
uv run pawtrace digitize --review smith2024/fig3 paper        # check and fix a panel reference over its figure
uv run pawtrace digitize --panel smith2024/fig3 --figure "Fig. 3B"   # guided check of the gates read off Fig. 3B
```

- **calibrate:** click two x ticks and two y ticks and type their values; each axis is
  linear or log. The four points define the axes, so rotated and skewed plots work too.
- **trace:** named series, each a `curve`, `scatter` or `bars` series (bars need a label
  per point; list them once and clicks take them in order). Error bars per point. Drag to
  move, Delete to remove, Ctrl+Z / Ctrl+Shift+Z, Ctrl+S to save. Pinch or Ctrl+wheel
  zooms, two-finger scroll or drag pans, a loupe shows the pixels under the cursor.
- **colour snap (off by default):** moves a click to the nearest pixel of a picked colour.
  It's plain pixel matching, and the saved file records when it was used. For papers whose
  `rights.rules.ai_tools` is `never`, the command prints a note.
- **provenance** in `meta.digitization`: `tool: pawtrace digitize`, `method: manual`,
  `by: human` (plus `--by NAME`), date, the calibration, the image's file name and
  sha256, the snap settings, and `series_sha256` (a hash of the numbers as saved, so a
  later hand edit shows). Each series keeps its clicked pixels in `meta.px`. An agent
  drafting a digitization passes `--agent`: the file then says `by: agent`, a review saved
  that way says `reviewed_by: agent`, and neither counts as a person's check (refused for
  papers whose `ai_tools` rule is `never`).
- **review:** `--review <panel> <reference>` reads the reference file (any format), places
  its points on the figure once the axes are calibrated, and shows the original points
  under the edited ones. Points you don't move keep their exact values. The page shows the
  residual live (points moved, added and removed, max |dy|, RMS); saving records
  `meta.review` (`reviewed_by: human` once you tick *mark reviewed*, the date, the
  original's path, format, sha256 and git commit, the residual). A curves-json reference is
  rewritten in place with the previous version in `meta.history`; other formats are saved
  next to it as `<name>.json`, and the command prints the `path:`/`format:` change for
  the panel. `--options '{...}'` replaces the reference's reader options for the review
  (e.g. a table-csv `err:` mapping), and `--out` writes the result somewhere else. A later review of the same image starts from the saved calibration.
- **one file, two pages:** a save never replaces work the page hasn't seen. When the file changed
  since this session opened or saved it, the save is refused and this page's version goes beside
  it as `<name>.conflict-1.json`, so both are kept.
- **the figure:** pass the image, or set `figure: {image, page, crop, dpi}` on the panel or
  on one reference (`${var}` paths work, so restricted figures can stay outside the repo), or
  describe each figure under `figures:` (below).
- **guided checks:** `--figure LABEL` (or **Start** on the web UI's Figures page, or `pawtrace
  review --start N`) opens the figure the panel's gates were read from with a step list: find the
  figure (the page opens zoomed on it, the rest dimmed), click the two x ticks and two y ticks it
  names (their values filled in), trace each series it names (with where the gates read it,
  e.g. "24–27 Hz, 128–132 Hz"), save. The tool moves on to tracing once the axes are set. Then the
  **compare** step lists every gate read off that figure: the agent's by-eye reading, the same
  value computed from the person's trace (and whether the gate passes on it), the threshold now
  and a suggested one. **Use these thresholds** writes them into the panel YAML (only that gate's
  lines; comments stay) with `source: {method: digitize, by: human, digitization: …}` and a
  `history:` entry; **Keep as is** records the decision and links the trace. Nothing changes
  without the click; agents' sessions (`--agent`) can't decide, and a preregistered panel refuses
  a threshold change. Running it again carries on with the saved trace.
- **opening the page elsewhere:** `--browser` opens it here; `--open-cmd 'CMD {url}'` runs
  any opener (`{url}`, `{port}`), e.g. a script that forwards the port over ssh to another
  machine's loopback and opens it there. The URL is printed only to a terminal: under
  systemd or a pipe we print the port without the token (`--url-file PATH` writes the full
  URL to a 0600 file), and `--open-cmd` also gets it in `$PAWTRACE_URL`.

## Figure values need a person's eyes

Numbers read off a plot (a position on its axes: curves, scatter, bars, box plots, histograms,
heatmaps), traced with a tool or read by eye, are easy to get slightly wrong, and a gate built on a wrong number
passes or fails for the wrong reason. So every value a gate compares against says where it
came from, and a figure value an agent made counts only after a person has checked it over
the figure. Agents may draft digitizations; a person signs them off.

```yaml
references:
  rates:   {path: …/rates.json, format: json-table, series: v, source: text}   # typed from the text: nothing to review
  curve:   {path: …/fig3.json, format: curves-json, series: paper,
            source: {from: figure, figure: "Fig. 3", method: by-eye, by: agent}}
gates:
  near_fig4b:                       # a threshold read off a figure, not a reference
    check: in_range
    value: peak_ratio
    lo: 0.5
    hi: 1.5
    why: "Fig. 4B: about 0.9 by eye …"
    source: {from: figure, figure: "Fig. 4B", method: by-eye, by: agent}
```

- **`source:`** on a reference, or on a gate whose thresholds were read off a figure: `text`,
  `table` or `caption` for numbers printed in the paper (a label printed inside a figure counts
  too; nothing to review), or `{from: figure, figure, method: digitize | by-eye, by: human |
  agent}` for values read off a plot's axes. Gates may add
  `reference: <name>` (or `paper/panel:name`) when the reading comes from a reference's
  figure values — that reference's review settles the gate too — or `digitization: <file>`
  for the curves-json file a person traces the figure into (default
  `papers/<paper>/digitization/<figure>.json`; a person's trace there counts too), and `read: N`
  for the number a by-eye reading gave (the guided check's suggestions start from it).
  `source:` isn't part of the gates hash.
- **the file wins:** a curves-json file saved by `pawtrace digitize` records who made it and
  whether a person reviewed it (`meta.review.reviewed_by: human`, *mark reviewed* ticked).
  A file whose numbers changed after that save counts as unchecked again.
- **states:** `text`, `human` (a person made it: a `pawtrace digitize` file of theirs, or
  `by: human` in the YAML, which only a person writes), `reviewed` (an agent made it, a person
  checked it), `pending`, `unknown` (a reference with no `source:`, or a gate whose `why`
  says "by eye" with no `source:`).
- **`pawtrace review`** lists every pending value, numbered, with the exact `pawtrace digitize`
  command that opens it over its figure (`--review <panel> <reference>` for a reference; a guided
  `--figure` check for a gate's thresholds), the gates that read it, and the `ai_tools: never`
  note; `--start N` opens entry N's guided check. It also lists figures a person has traced whose
  gates have no compare decision for that trace yet. `--by NAME` and `--open-cmd CMD` are copied into the commands, `--all` lists the
  settled values too, `--write` writes `REVIEW.md` (`paths.review`), and `--json` is the
  same list for scripts. The web UI's Figures page shows the same queue (`/api/review`).
- **runs, imports and stage freezes wait too:** `pawtrace run`, `import` and `stage freeze` refuse (exit 2, naming each value and pointing at
  `pawtrace review`) while the panel's gates, references, or config values rest on a pending
  or unknown value. Config values read off a figure go in `run.sources: {key: source}` and
  count only for configs that have the key. A wiring check still runs: configs listed in
  `run.wiring_only` record `wiring_only: true` and `verdict: not meaningful`, and status,
  seed-stats and final runs leave them out.
- **resources** say what one run needs from the machine: `run.resources: {mem_bound, gpu, cpu_threads,
  ram_gb}`, all optional. `mem_bound` is `true`, an int or `"all"` for a run limited by memory
  bandwidth rather than CPU; `gpu` is GPU shares; `cpu_threads` is the threads the run keeps busy;
  `ram_gb` is the peak RAM in GB. Lint rejects other keys and bad values. pawtrace only validates
  and prints them: `pawtrace resources [PANEL ...]` (globs work) lists each panel's declaration, and
  a job runner reads `--json` to schedule runs. A panel that declares none has nothing known; the
  runner picks its own default.
- **lint** warns on every pending or unknown value (and names the gates that read it);
  agent-made values on a paper whose `ai_tools` rule is `never` are errors.
  **`prereg freeze`** refuses while any gate rests on a pending or unknown value; `--force`
  doesn't override it.

### Describing a figure for the guided check

```yaml
figures:
  "Fig. 2H":                                  # the label the gates' source.figure uses
    image: papers/x/figures/fig2.webp         # default: the panel's figure: (page/crop/dpi for PDFs too)
    view: [1640, 1640, 2500, 2478]            # image pixels the page opens on; nothing is cut
    x: {ticks: [0, 150], label: "Frequency (Hz)"}   # the two ticks to click (scale: log too)
    y: {ticks: [0, 7.0e-8], label: "V^2/Hz"}
    series:                                   # what to trace, named as the run series it stands in for
      psd_pd: "DBS Off, the grey line"
      psd_dbs: {trace: "DBS On, the black line", kind: curve}
    metrics:                                  # where the figure plots something else than the run
      dbs_beta_ratio: {op: value_at, of: trace.beta_130hz, x: 2.5}
      run.r2abs_RR: {op: fold_abs, of: trace.r2_RR}   # bind a run series to a computed one
```

A traced series stands in for the run series of the same name, so the panel's own metrics compute
each gate's value from the trace; `metrics:` overrides a metric (or binds a `run.<series>`) where
the figure shows something else. Without `series:` the step list asks for the run series the
gates read, described by the panel's `outputs:`. A gate whose thresholds sit around a by-eye
reading records the number: `source: {…, read: 6.8e-8}` (in the gate value's units). The compare
step then suggests thresholds with the same margin around the traced value (scaled when the
reading, the trace and the thresholds are all positive, shifted otherwise); without `read` it
shows the traced value and the verdict but suggests nothing.

## The local API

`pawtrace serve [PROJECT]` serves pawtrace's views and the project's files as a local JSON
API, for a web front end or any other tool. It uses the same guards as `digitize`
(loopback only, a session token, JSON-only POSTs), makes no model calls, and reads the
files fresh on every request. It writes only when asked: a file in a writable space, an
overlay PNG, or a digitization.

```bash
uv run pawtrace serve                                   # the project around the current folder
uv run pawtrace serve ../myproject --notes ~/notes/myproject --edit-cmd 'myeditor {path}' --url-file /run/user/1000/pawtrace.url
uv run pawtrace serve ../projA ours=~/notes/ours ../projB --notes projA=~/notes/a --notes projB=~/notes/b   # a workspace, one server
```

With several entries (projects, or notes-only folders as `NAME=DIR`), the front end shows them all in
one window, side by side in that order, and its Figures page covers every project
([docs/api.md](docs/api.md) § Several projects: a workspace).

- **views:** the overview (every paper's scores by stage and its open tasks, live for several
  people at once), each paper (spec items, ledger, questions, panels with gate verdicts and overlays), intake and
  review forms in notes folders with their marks, and every panel reference with how it was
  made. `pawtrace digitize` sessions run inside it too.
- **host interface:** spaces (the project's checkouts and the notes folders), list / stat /
  read / write files (writes are compare-and-swap on the file's sha256), open a file in your
  editor, and a small state store for a front end's tabs and preferences.
- **settings that belong to one machine** (notes folders outside the repo, the editor,
  whether checkouts are writable) go on the command line or in
  `$XDG_CONFIG_HOME/pawtrace/ui.yaml`, never in the project.

Routes, fields and guards: [docs/api.md](docs/api.md).

The front end ([web/](web/README.md)) is built on densk-core, the shared UI core of densk: tabs,
split panes, a sidebar over the notes folders and checkouts, PDF / markdown / code / image viewers
and editors, and pawtrace's own pages (overview, papers, panels, reviews, figures, digitize).
Review forms open in the editor, so marking one is editing it, with a conflict check against other
editors. `pawtrace serve` serves its build at `/` (committed, so a plain clone needs no build
step). The desktop app ([desktop/](desktop/README.md)) is a window over it: it starts `pawtrace
serve` for a local project, or follows a server on another machine through a loopback tunnel, and
keeps the session token in memory.

## Overview and tasks

`pawtrace overview` (and the app's Overview page) shows every paper on any branch or tag: its score in
each replication stage, frozen or not, and what still needs doing. `~` marks a score nobody froze.

```bash
uv run pawtrace overview                                        # --json for a script
uv run pawtrace task add base2016 "ask for the dataset" --blocks "the freeze"   # starts open
uv run pawtrace task list --mine                                # or --owner NAME, --paper ID, --unassigned, --all
uv run pawtrace task take base2016/plots                        # a computed task: plots, compare, candidates, gaps, recheck
uv run pawtrace task release base2016/plots                     # put it back
uv run pawtrace task done base2016/ask-for
```

Each task is one small file, `papers/<paper>/tasks/<id>.yaml`, so two people adding some at once merge
cleanly. Plots waiting for a person, unread candidates, gaps and out-of-date verdicts are worked out
from the records: they show up and go away by themselves. People take open tasks; nobody hands one to
someone else. An agent takes one for the person it works for (`--by "Ada Smith" --agent helper`). Your name is `by` in the user config, or
`$PAWTRACE_CLAIMANT`.

"Running now" on the overview, and `pawtrace jobs`, show what's going for the project on this machine.
`pawtrace run` shows by itself; put `pawtrace job` in front of anything else. It passes the command's input,
output, signals and exit code through, and its record is a small local file that changes no result.

```bash
uv run pawtrace job --paper base2016 --task ask-for --name "parameter sweep" -- ./sweep.sh 1000
```

The command can write its progress, like `412/1000`, to the file named in `$PAWTRACE_PROGRESS`. With a job
runner, name what prints its jobs as JSON (the format is in `src/pawtrace/jobs.py`) in this machine's
`ui.yaml`; a project's own config can't set it:

```yaml
jobs: [myrunner, status, --json]   # or a file's path
jobs_id: MYRUNNER_JOB              # the variable its jobs find their own id in, so a run isn't shown twice
jobs_progress: MYRUNNER_PROGRESS   # and the one for its jobs' progress file: a run's progress then shows there too
```

A task owner's name opens their contact card: `people/<name>.yaml`, which each person writes for
themselves, or not at all. Every field is optional. **Whoever can read the repo can read the cards, so in
a public repo they're public.**

```bash
uv run pawtrace people set --github adasmith --discord ada_s --link "Site=https://example.org"
uv run pawtrace people                                          # everyone's
```

`pawtrace versions` says where your copy stands against the project's shared main, and whether this is the
pawtrace the project pins; the overview shows the same under its title. Both use what was last fetched.
`--fetch` (or "check now" on the page) fetches first, and never pulls, merges or switches anything: when
you're behind, it prints the command for you to run. Tasks and scores that exist only in your copy are
marked as not shared yet. If the project is several repos, or people work from forks, name the shared ones:

```yaml
repos:
  - {name: data, path: ., shared: https://github.com/lab/project-data}
  - {name: code, path: [../repo, ..], shared: https://github.com/lab/project}   # a list: the first that's there
```

Headings and grouping are the project's own, in `pawtrace.yaml`:

```yaml
title: my-lab/my-project/       # what headings show; name stays the one in addresses
overview:
  by: apparatus                 # what papers run on, in your field's word
  fold: [ingredient]            # roles listed on one line instead of rows
  papers:                       # in the order shown
    base2016: {name: Base 2016, role: apparatus}
    method2024: {name: Fast method, cite: Method 2024, role: method, runs_on: base2016}
    other2025: {name: Other method, runs_on: base2016, confirmed: false}   # our reading, not the paper's words
```

Which snapshot and which branch count: [docs/design.md](docs/design.md) § The overview and tasks.

## Seed stats, preregistration, panel claims, author questions (optional modules)

Turn each on with `pawtrace modules enable <name>`. All four read and write plain files
and never run anything themselves.

```bash
uv run pawtrace seed-stats smith2024/fig2 --target-halfwidth 0.1   # pass rates across seeds
uv run pawtrace prereg freeze smith2024/fig2 --seeds 100-119      # before the final runs
uv run pawtrace prereg freeze smith2024/fig3 --seeds 100-119 --side alt_x=100-102   # …and a comparison the plan names
uv run pawtrace run smith2024/fig2 --seed 100 --seed 101           # the final runs: name each reserved seed (100 … 119)
uv run pawtrace prereg check                                      # also part of `pawtrace lint`
uv run pawtrace seed-stats smith2024/fig2 --final                 # the final runs' pass rate
uv run pawtrace claim smith2024/fig2 --by agent-a --task "tune the window gate" --ttl 2h
uv run pawtrace claims
uv run pawtrace release smith2024/fig2 --by agent-a
uv run pawtrace questions --write                                 # QUESTIONS.md, send-ready
```

- **seed-stats:** per panel and config, from the run records' latest checks: each seed's
  verdict (the newest record per seed), the pass rate k/n with a Wilson interval, per-gate
  pass rates, and n / mean / std / min / median / max of every scalar metric. Records last
  checked with other gates than the panel has now are left out (`--any-gates` keeps them);
  `--target-halfwidth` says how many seeds would narrow the interval that far; `--final`
  counts only preregistered final runs. A run whose settings aren't its config's now (made with
  `--set`, or before an edit) is left out and named, as in a stage score.
- **preregistration:** `prereg freeze` writes `papers/<paper>/prereg/<panel>.yaml` (commit
  it): the gate config and its `gates_hash`, the run config, the adopted deviations, and a
  set of fresh seeds reserved for the final runs. It refuses seeds already used in run
  records or in a ledger entry's `tested_on`. Freezing again needs `--reason`, and the old
  freeze stays in `history`. The reserved seeds aren't in `run.seeds`, so `pawtrace run` and the stage
  score don't touch them: run them with `run <panel> --seed N` (repeatable), once each, then read them with
  `seed-stats <panel> --final`, which counts only reserved seeds first run after the freeze with the frozen
  config. The config block in the file must match its hash, and only keys that were neutral at the freeze
  may differ. `prereg freeze` refuses while a gate rests on a figure value no
  person has checked (see Figure values need a person's eyes). `prereg check` errors when the gates, a
  reference they read, `run.headline`, the config or the deviations changed after the freeze, a reserved
  seed was used before it, or a final run was checked with other gates; it warns on runs outside the
  reserved seeds and on reserved seeds run twice, on one record or two.
  - **Side configs** are the comparison runs a plan names beside the final ones, e.g. another reading of an
    unclear value. `--side NAME=SEEDS` (repeatable; the name alone takes the reserved seeds) freezes the
    config's settings with its own seeds, which may be reserved ones, so both can start from the same
    seeds. `prereg check` accepts those runs and lists them apart. Any other config on a reserved seed, or
    a side config on a reserved seed it wasn't named for, is still an error.
  - **They never count towards the score.** `--final`, stage scores and every verdict view leave them out, even when
    one is made the panel's default config or asked for by name; `stage freeze` refuses then. To score
    one, freeze again with it as `--config`.
  - **After the freeze,** `prereg add-side <panel> --side NAME=SEEDS --reason "…"` names one more. It goes in
    `prereg/side/<panel>.yaml` (commit it) and the freeze isn't touched, so this also works on freezes from before
    side configs. It never reads as planned: `check` shows it as added after the freeze, or, when it had already run
    since the freeze (on any seed), as added late, with a warning that stays. A seed used before the freeze stays an error.
- **panel-claims:** one lock file per panel, `{panel, by, task, claimed_at, expires_at}`.
  A second live claim is refused (exit 1); your own claim renews; claims expire (default
  4h) and the next claimer takes over. Files live in the git common dir
  (`.git/pawtrace-claims/`), so every worktree of the repo sees the same claims; outside
  git, or in a repo that ignores the project folder, they go in `.pawtrace-claims/`; set
  `paths.claims` to put them elsewhere. Writes are atomic (`os.link`), so two claimers
  can't both win.
- **author-questions:** questions live in each paper's `ledger.yaml` under `questions:`
  (`question`, `why`, `items`, `panels`, `evidence`, `status: open | answered-by-us | asked
  | answered`, `asked`, `to`, `answer`, `answer_source`). `pawtrace questions` renders them
  grouped by paper and panel as markdown you can paste into an email (default: the open
  ones; `--all`, `--status`). It's a template: what to ask is up to you. The
  `## author questions` section of `SPEC.md` uses the same renderer.

## Replication stages and the clean-room lock

A replication goes through stages, each scored on the same gates, and the gaps between the
scores are the finding: how far the paper alone gets you, what similar work by others adds, what the
authors' code adds, what only the authors could answer.

```
paper-only   built from the paper by someone who has never seen the authors' code
similar-work + what papers and public code by others say about the same gaps (never the paper's own code)
code         + the authors' published code (where its license and your rules allow)
authors      + the authors' answers, only for what the earlier stages couldn't settle
```

```bash
pawtrace add-paper smith2024                       # starts in paper-only (stages/current.yaml)
pawtrace guard --install                           # pre-commit guard for the lock and frozen files
# … intake, gaps, build, run, check: runs are stamped stage: paper-only
pawtrace stage freeze smith2024 --name first-pass  # commits stages/paper-only--first-pass.yaml, tags pawtrace/smith2024/paper-only/first-pass
git switch -c smith2024-similar pawtrace/smith2024/paper-only/first-pass
pawtrace stage open smith2024 --stage similar-work # nothing to look up? skip it: --stage code --reason "..."
pawtrace similar-work open smith2024               # before reading: locks you out of its paper-only stage
# … new ledger entries (stage: similar-work, hint: {link, license, relation}, revises: [...])
pawtrace stage freeze smith2024 --name sweep
git switch -c smith2024-code pawtrace/smith2024/similar-work/sweep
pawtrace stage open smith2024 --stage code         # builds on the similar-work snapshot
pawtrace code open smith2024                       # fetches the code outside the repo, records the exposure
# … new ledger entries (stage: code, revises: [...], contradicts_paper: "...") and new configs
pawtrace stage freeze smith2024 --name final
pawtrace stage report smith2024                    # paper-only/first-pass 12/20 → similar-work/sweep 14/20 → code/final 16/20, and what each changed
```

Importing runs made elsewhere (no `import:` mapping, or a `*.panel.json` file: PanelData JSON
whose `meta.seed` / `meta.config` / `meta.commit` fill the record; `--seed` overrides):

```bash
pawtrace import smith2024/fig2 runs/seed*.panel.json --config adopted                  # the headline's records
pawtrace import smith2024/fig2 low/seed*.panel.json --role sensitivity --label "low drive"  # beside it
```

`import` warns when a record lacks an output the panel declares (`outputs:`), when it names no
config, and when an adopted ledger entry's sensitivity reading still has no record. One file is
one record: importing it again under another config, role or label is refused.

- **Frozen is immutable.** A snapshot holds a hash of every spec item, ledger entry, author
  question (what was asked; answers can come later), panel gate config and run config, the
  commit and its score; its tag is on the commit that adds it. Once a later stage builds on it,
  `pawtrace lint` errors on any change to what it froze. Later stages add items and entries
  (`stage: code`) that point back with `revises:` and record disagreements with
  `contradicts_paper:`; new run configs get new names; the gates, the references they read, the seeds
  and `run.headline` never change between stages (snapshots from before pawtrace recorded references
  and seeds show as "not recorded").
  Snapshots of the stage that's still open can follow each other (a first pass, a best effort).
- **Similar work** is one short search, and every entry it adds says where the hint came from
  (`hint:` with the link, its license, and whether the source says it about the `same-model`, a
  `related-group` does it that way, or it's `our-inference`) and what it `revises`. A copy or port of the
  paper's own code is still `code`. A paper whose code stage is already frozen can still get it, two
  ways that every score tells apart: a **blind pass** from the paper-only snapshot by a context that has
  seen nothing later (`similar-work (blind, from paper-only)`), or a **late step** on the newest
  snapshot (`stage open --stage similar-work --late`, `similar-work (late, on top of code)`). Neither
  changes what was frozen. A panel the search didn't touch keeps the result below it, marked as carried.
- **Scores** are the required gates passed, summed over the paper's panels (a panel with no run
  in a stage still counts its gates), judged by re-checking the stage's latest run of each
  panel's default config on its first listed seed against the current gates (`freeze --config`
  / `--seed` pick others; `--unstamped-runs` counts runs from before stages existed, for a
  backfill). `stage report` reads every branch's snapshots through their tags. An import counts
  for the config it names (`import --config`); imports that name none (from before `--config`)
  count as they always did until the panel has a named import, then stop counting. A run counts only
  with the settings its config holds now: one made with `--set`, or before the config was edited, is
  left out and listed with why. If the only difference is keys your panel's code filled in itself, write them
  into the config and the run counts. Keys that can't change a result don't matter: `workers`, and what the
  panel lists in `run.neutral_keys: [threads, cache_dir]`. Imports whose settings differ or aren't in the
  file still count, with a warning. A panel that can't be read stays in the total and blocks a freeze.
- **Every view shows the run the score reads.** `status`, `panels`, `check`, `overlay` and the app pick
  the same run (or mean) as the stage score, not the newest one. A panel with only other runs (another
  config, seed or stage, changed settings) has no verdict; its newest run is named with why it isn't
  the score. Wiring checks and sensitivity readings are never picked. A saved verdict is marked until
  `pawtrace check` runs again when its gates were edited since, a reference they read changed, or
  pawtrace's own gate rules did (docs/design.md § Gate rules); a reference whose file isn't in this
  clone is named, not called changed.
- **A mean over seeds.** When the paper's numbers rest on several runs, list them all and say how
  they combine: `run.seeds: "0-15"` with `run.headline: mean` scores the mean over every listed
  seed (one record per seed; `freeze` refuses while any is missing), each series averaged and the
  gates judged on the mean. The snapshot records the seed set (seeds, record ids, a hash over
  their data, which lint checks against the records), how many seeds pass on their own, and the
  spread: mean, sd, min and max of every scalar metric and of every series up to 64 points.
  `--seed` still freezes one seed. Lint warns when a panel's seeds disagree with the ledger entry
  that says how many repeats there are (`run.seeds_from: <entry>`, else an adopted entry on one of
  the panel's items named like `*.repeats` / `*.seeds`), and when several seeds are listed without
  `run.headline`.
- **Side analyses** (a search, a diagnostic) are panels with `scored: false`: judged and listed in the
  report, not in the stage totals. Only a panel without required gates can be one.
- **Held panels** wait for a person: `pawtrace run` refuses a panel whose gates, references or settings rest
  on a figure value nobody has checked (`pawtrace review`). Until the check, a panel like that which never ran
  is outside the stage totals, and the score says so: `12/15 (2 panels held, 6 gates)`. It doesn't block a
  freeze, unless every scored panel is held or something else is wrong with its values. Once it has any run record (a wiring check too), or its values are checked, it counts like
  every other panel. Snapshots frozen before this keep the score they recorded.
- **Sensitivity readings** sit beside the headline, never in it:
  `pawtrace import <panel> files… --role sensitivity --label "input at half strength"`. Status, the
  app, seed-stats' config groups and stage scores skip them; `stage report` lists each label per
  snapshot, checked on the gates of the series it holds (a record of one scenario of a
  three-scenario panel is checked on that scenario's gates; the rest show as not checked), as a
  mean over its seeds when the panel's headline is a mean. A ledger entry that adopts a
  sensitivity check names it (`sensitivity: [{panel, label}]`), and `import` and `lint` warn
  while no record carries that label.
- **The lock.** `pawtrace code open` (or `pawtrace code declare` for code read some other way)
  records an exposure in `stages/exposures.yaml`, in the worktree's git folder, and for
  `$PAWTRACE_ACTOR` in pawtrace's state folder. While a branch is in `paper-only`, any of those
  makes `run`, `import`, `check`, `stage freeze` and `lint` refuse that paper, and the guard
  refuses commits to its files; deleting the record or `current.yaml` doesn't lift it (git
  history keeps it). `code open` refuses in `paper-only` and `similar-work`, and when the policy says `off-limits`,
  and a paper-only stage can't hold `source: authors-code` entries. Reading similar work
  (`pawtrace similar-work open` / `declare`) is a second kind of exposure with its own record
  (`stages/similar-work-exposures.yaml`): it locks that paper's paper-only stage and nothing else.
  The code locks the similar-work stage too. The hook lives in the hooks
  folder every worktree shares; it finds pawtrace through `$PAWTRACE_PYTHON`, the interpreter it
  was installed from, or `PATH`.
- **What it can't see:** code or similar work read without telling it until someone declares it, and an agent
  that moves to a fresh worktree without `$PAWTRACE_ACTOR` set. A harness closes that gap by
  setting `PAWTRACE_ACTOR` and refusing direct clones of the authors' URLs.

`pawtrace playbook replication` has the whole workflow.

## Quick start

```bash
uv sync --group dev
uv run pawtrace init myproject --paper smith2024 --profile minimal
cd myproject
uv run --project .. pawtrace playbook intake
uv run --project .. pawtrace lint
```

Every command prints readable text, or JSON with `--json`. Exit codes: 0 ok / gates
pass, 1 gates fail or lint errors, 2 bad input.

```text
pawtrace init | add-paper | modules | lint | spec show|render | extract run|show|seed | panels | resources | run | import | check | runs | overlay | digitize | status
         | seed-stats | prereg freeze|add-side|show|check | claim | release | claims | questions | playbook | gates
```

## Worked examples

Three papers being rebuilt with pawtrace in [adaptive-dbs](https://github.com/nynxlabs/adaptive-dbs).
Each page shows what came from the paper, what we had to fill in, and what we've checked so far.
They're all in progress: none is a finished replication.

| Paper | From the paper | Filled in | Checked so far |
| --- | --- | --- | --- |
| [Kumaravelu, Brocker & Grill (2016)](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/kumaravelu2016/README.md), a brain circuit | the equations and constants, listed [by table and section](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/kumaravelu2016/README.md#whats-implemented) | [what the paper leaves open or contradicts](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/kumaravelu2016/README.md#conventions-and-interpretations), with the choice we made and why | [our audit](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/kumaravelu2016/audit.md) of the code against the printed equations and tables. The [32 checks against its figures](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/kumaravelu2016/README.md#exit-gates-pawtrace-panels) are written down, but their results aren't published yet |
| [van Albada & Robinson (2009)](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/vanalbada2009/README.md), a brain circuit | the equations, and most of the parameters | [a table cut off in the copy we read](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/vanalbada2009/README.md#where-we-filled-gaps): we worked its missing values back from other numbers the paper prints | with those values, the resting firing rates and loop gains match the printed ones. That's partly by design, since the values came from the same numbers. Results for its spectra aren't published yet |
| [Join et al. (2026)](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/holgado2010/README.md), a controller and the circuit it runs on | the circuit's equations and values, and [the control law](https://github.com/nynxlabs/adaptive-dbs/blob/main/controllers/parkinsons/baselines/model_free_ip.py) | how one signal is estimated, how the simulation steps through time, and the sign of one input, which two papers print differently | [tests of the circuit](https://github.com/nynxlabs/adaptive-dbs/blob/main/plants/parkinsons/holgado2010/test_holgado2010.py) and [of the controller](https://github.com/nynxlabs/adaptive-dbs/blob/main/tests/test_model_free_ip.py). Results against its figures aren't published yet |

The pages and code name entries in each paper's spec and ledger. Those files aren't public yet.

## Tests

```bash
uv run --group dev pytest -q
```

## License

Apache License 2.0, Copyright (c) 2026 nynxlabs LLC — see `LICENSE` and `NOTICE`.

The code is Apache-2.0; our names, logos and icons are not. They stay all rights reserved, so a fork
uses its own (`NOTICE`).
